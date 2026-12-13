"""Painter's HBO object streams, read in place.

One pass checks the whole stream and notes where each object and array begins.
From then on the bytes are the model: values are decoded only when asked for.
"""
from array import array
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
import struct
from .errors import Limits, check, fail

MAGIC = 0x1B7C2FDD.to_bytes(4, "little")
OBJECTS, ARRAYS, PACKED, STRING = (18, 20), (17, 19), 17, 16
# Bytes per primitive type code. The two encodings disagree on code 9.
INLINE = {0: 0, 1: 4, 2: 8, 3: 12, 4: 16, 5: 4, 6: 8, 7: 12, 8: 16, 9: 8, 10: 1, 11: 4, 12: 8, 13: 36, 14: 64, 15: 8, 21: 8}
REGISTRY = {code: size for code, size in INLINE.items() if code} | {9: 4, 22: 16}
FLOATS, INTEGERS, UNSIGNED = (1, 2, 3, 4, 13, 14), (5, 6, 7, 8), (9, 11, 12, 21)


@dataclass(frozen=True)
class RawValue:
    """A stored value whose meaning is unknown; bytes(value) is exactly what the file holds."""
    code: int
    data: bytes

    def __bytes__(self):
        return self.data


class Document:
    """A checked stream. Records number its objects and arrays in stored order."""
    def __init__(self, raw, dataset="", limits=Limits(), cancel=None):
        self.raw, self.dataset, self.limits, self.cancel = raw, dataset, limits, cancel
        self.types, self._inline = [], {}  # Type definitions as (name, fields).
        # Per record: first byte, first item, end, the record after its last child, and its type.
        self._starts, self._bodies, self._ends, self._nexts = (array("I") for _ in range(4))
        self._types, self._twins = array("i"), (None, {})
        if raw[:4] != MAGIC:
            self._invalid(0, "Not an HBO stream")
        family, tag, position = self._uint(4), self._uint(12, size=1), 13
        if family > 1 or tag not in (18, 19):
            self._unsupported(4, "Unknown HBO encoding")
        self.registry = family == 1
        self.sizes = REGISTRY if self.registry else INLINE
        if self.registry:
            count, position = self._uint(16), 20
            if raw[20:24] == b"\xff\xff\xff\xff":  # The types come first instead of at first use.
                for _ in range(count):
                    _, position = self._typedef(position, len(raw))
                if len(self.types) != count:
                    self._invalid(20, "Malformed type table")
        position = self._scan(18, position, len(raw), 0)
        if position != len(raw) or not self._starts:
            self._unsupported(position, "Unexpected data after the root object")

    # Reading bytes.

    def _invalid(self, offset, message):
        fail("HBO_INVALID", message, dataset=self.dataset, offset=offset)

    def _unsupported(self, offset, message):
        fail("HBO_UNSUPPORTED", message, dataset=self.dataset, offset=offset)

    def _end(self, position, size, limit):
        if size > limit - position:
            self._invalid(position, "Value extends past the end of its container")
        return position + size

    def _uint(self, position, limit=None, size=4):
        return int.from_bytes(self.raw[position:self._end(position, size, len(self.raw) if limit is None else limit)], "little")

    def _name(self, position, limit):
        end = self._end(position + 4, self._uint(position, limit), limit)
        return self.raw[position + 4:end].decode("utf-8", "surrogateescape"), end

    def _typedef(self, position, limit):
        index, position = self._uint(position, limit), position + 4
        if index != 0xFFFFFFFF:
            if index >= len(self.types):
                self._invalid(position - 4, "Unknown type reference")
            return index, position
        name, position = self._name(position, limit)
        count, position, fields = self._uint(position, limit), position + 4, []
        for _ in range(count):
            field, position = self._name(position, limit)
            fields.append((field, self._uint(position, limit)))
            position += 4
        self.types.append((name, fields))
        return len(self.types) - 1, position

    def _count(self, kind, body):
        return len(self.types[kind][1]) if self.registry else self._uint(body - 2, size=2)

    def _field(self, kind, index, position, limit):
        if self.registry:
            return *self.types[kind][1][index], position
        name, position = self._name(position, limit)
        return name, self._uint(position, limit, 1), position + 1

    def _null(self, position):
        """Bytes used by a missing object at this position, or 0 when there is one."""
        if self.registry:
            return 0 if self._uint(position) else 4
        return int(self.raw[position] == 255)

    # The checking pass.

    def _scan(self, code, position, limit, depth):
        """Check one value, note its objects and arrays, and return where it ends."""
        if depth > self.limits.max_depth:
            fail("LIMIT", "Objects are nested too deeply", dataset=self.dataset, offset=position)
        start, end = position, 0
        if code in OBJECTS:
            self._end(position, 4 if self.registry else 1, limit)
            if null := self._null(position):
                return position + null
            if self.registry:
                end = self._uint(position)
                self._within(position + 4, end, limit)
                kind, position = self._typedef(position + 4, end)
            else:
                if self.raw[position]:
                    self._unsupported(position, "Unknown object flag")
                end = self._uint(position + 1, limit)
                self._within(position + 5, end, limit)
                name, position = self._name(position + 5, end)
                position = self._end(position, 2, end)
                kind = self._inline.setdefault(name, len(self.types))
                if kind == len(self.types):
                    self.types.append((name, None))
            position = self._scan_object(start, position, kind, end, depth)
        elif code in ARRAYS:
            if not self.registry:  # Arrays of plain values store no end.
                end, position = self._uint(position, limit), position + 4
                if end:
                    self._within(position, end, limit)
            count, position = self._uint(position, end or limit), position + 4
            if self.registry and code == PACKED and count:
                kind, position = self._typedef(position, limit)
                record = self._open(start, position, -1)
                for _ in range(count):
                    position = self._scan_object(position, position, kind, limit, depth + 1)
            else:
                record = self._open(start, position, -1)
                for _ in range(count):
                    item, position = (18, position) if self.registry else (self._uint(position, end or limit, 1), position + 1)
                    position = self._scan(item, position, end or limit, depth + 1)
            self._close(record, position)
        elif code == STRING:
            return self._end(position + 4, self._uint(position, limit), limit)
        elif code in self.sizes:
            return self._end(position, self.sizes[code], limit)
        else:
            self._unsupported(position, f"Unknown type code {code}")
        if end and position != end:
            self._invalid(position, "Value does not end where it says it does")
        return position

    def _scan_object(self, start, position, kind, limit, depth):
        record = self._open(start, position, kind)
        for index in range(self._count(kind, position)):
            _, code, position = self._field(kind, index, position, limit)
            position = self._scan(code, position, limit, depth + 1)
        return self._close(record, position)

    def _within(self, position, end, limit):
        if not position <= end <= limit:
            self._invalid(position, "Value ends outside its container")

    def _open(self, start, body, kind):
        check(self.cancel)
        if len(self._starts) >= self.limits.max_nodes:
            fail("LIMIT", "Too many objects", dataset=self.dataset, offset=start)
        for column, value in ((self._starts, start), (self._bodies, body), (self._ends, 0), (self._nexts, 0), (self._types, kind)):
            column.append(value)
        return len(self._starts) - 1

    def _close(self, record, position):
        self._ends[record], self._nexts[record] = position, len(self._starts)
        return position

    # Using a checked stream.

    def type(self, record):
        return self.types[self._types[record]][0]

    def objects(self, types=None):
        """Every object, or those of the named types, in stored order."""
        wanted = {i for i, (name, _) in enumerate(self.types) if types is None or name in types}
        return (record for record, kind in enumerate(self._types) if kind in wanted)

    def fields(self, record):
        """An object's fields as (name, *place); value(*place) decodes one."""
        kind, position, child, found = self._types[record], self._bodies[record], record + 1, []
        for index in range(self._count(kind, position)):
            name, code, position = self._field(kind, index, position, len(self.raw))
            found.append((name, code, position, child))
            position, child = self._skip(code, position, child)
        return found

    def _skip(self, code, position, child):
        if code in OBJECTS and (null := self._null(position)):
            return position + null, child
        if code in OBJECTS + ARRAYS:
            return self._ends[child], self._nexts[child]
        return position + (4 + self._uint(position) if code == STRING else self.sizes[code]), child

    def value(self, code, position, child, node):
        """Decode a value; node(record) represents each object it refers to."""
        if code in OBJECTS:
            return None if self._null(position) else node(child)
        if code in ARRAYS:
            items, record, position = [], child + 1, self._bodies[child]
            if self.registry and code == PACKED:
                while record < self._nexts[child]:
                    items.append(node(record))
                    record = self._nexts[record]
                return items
            for _ in range(self._uint(position - 4)):
                item, position = (18, position) if self.registry else (self.raw[position], position + 1)
                items.append(self.value(item, position, record, node))
                position, record = self._skip(item, position, record)
            return items
        if code == STRING:
            data = self.raw[position + 4:position + 4 + self._uint(position)]
            try:
                return data.decode("utf-8")
            except UnicodeError:
                return RawValue(code, data)
        data = self.raw[position:position + self.sizes[code]]
        if code in FLOATS + INTEGERS:
            values = struct.unpack(f"<{len(data) // 4}{'f' if code in FLOATS else 'i'}", data)
            return values[0] if len(values) == 1 else list(values)
        if code in UNSIGNED:
            return int.from_bytes(data, "little")
        if code == 10 and data in (b"\0", b"\1", b"\xff"):
            return data != b"\0"
        return RawValue(code, data) if data else None

    # Objects keep the same id in every session: where they start, then which one starts there.

    def _at(self, start):
        if self._twins[0] != start:
            found = range(bisect_left(self._starts, start), bisect_right(self._starts, start))
            found = sorted((r for r in found if self._types[r] >= 0), key=lambda r: (self._nexts[r], -r))
            self._twins = start, {record: i for i, record in enumerate(found)}
        return self._twins[1]

    def id(self, record):
        start = self._starts[record]
        return f"{self.dataset}@{start}:object:{self._at(start)[record]}"

    def find(self, place):
        """The record for the part of an id after the @, or None."""
        start, _, index = place.partition(":object:")
        if start.isdecimal() and index.isdecimal():
            return next((r for r, i in self._at(int(start)).items() if i == int(index)), None)
