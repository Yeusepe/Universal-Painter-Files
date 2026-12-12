"""Bounded reader for Painter's HBO object streams.

Nothing is guessed, transformed or resynchronized: names, field order, type codes
and raw bytes are reported as stored. Offsets refer to the complete payload.
"""
from dataclasses import dataclass
from importlib.resources import files
import json
import math
import struct
from ..errors import Budget, Diagnostic, fail

MAGIC = 0x1B7C2FDD
_PRIMITIVE_SIZES = {
    family: {int(code): int(size) for code, size in sizes.items()}
    for family, sizes in json.loads((files(__package__) / "primitive_sizes.json").read_text("utf-8")).items()
    if family in ("inline", "registry")
}


@dataclass(frozen=True)
class Document:
    encoding: str
    data_version: int
    tree: dict
    registry: tuple = ()
    diagnostics: tuple = ()


class _Reader:
    def __init__(self, raw, budget, visitor=None):
        self.raw, self.budget = raw, budget
        self.limits = budget.limits
        self.pos, self.limit = 0, len(raw)
        self.registry = []
        self.diagnostics = []
        self.encoding = None
        self.visitor = visitor

    def emit(self, node):
        return self.visitor(node) if self.visitor is not None else node

    def error(self, code, message, *, category="invalid", offset=None):
        fail(code, message, category=category, offset=self.pos if offset is None else offset)

    def take(self, count):
        self.budget.check()
        if count < 0 or count > self.limit - self.pos:
            self.error("HBO_TRUNCATED", "Value extends beyond its source boundary")
        start = self.pos
        self.pos += count
        return self.raw[start:self.pos]

    def uint(self, size=4):
        return int.from_bytes(self.take(size), "little")

    def count(self, size=4):
        count = self.uint(size)
        if count > self.limits.max_items:
            self.error("HBO_COUNT_LIMIT", "Declared item count exceeds the limit", category="policy")
        return count

    def string(self):
        count = self.uint()
        if count > self.limits.max_string_bytes:
            self.error("HBO_STRING_LIMIT", "Declared string length exceeds the limit", category="policy")
        offset = self.pos
        return self.take(count), offset

    def name(self):
        raw, offset = self.string()
        try:
            return raw.decode("utf-8"), offset
        except UnicodeError:
            return raw, offset

    def boundary(self, end):
        if not self.pos <= end <= self.limit:
            self.error("HBO_BOUNDARY", "Object end offset is outside its containing boundary")
        old = self.limit
        self.limit = end
        return old

    def finish(self, old):
        if self.pos != self.limit:
            self.error("HBO_BOUNDARY", "Parsed object does not end at its declared offset")
        self.limit = old

    def primitive(self, code):
        size = self.sizes.get(code)
        if size is None:
            self.error("HBO_UNKNOWN_PRIMITIVE", f"Unknown {self.encoding} primitive code {code} (0x{code:X}); stream remains opaque", category="unsupported")
        offset = self.pos
        raw = self.take(size)
        node = dict(kind="primitive", code=code, offset=offset, raw=raw, value_type="uninterpreted")
        if code in (1, 2, 3, 4, 13, 14):
            values = [value if math.isfinite(value) else str(value)
                      for value in struct.unpack("<" + str(size // 4) + "f", raw)]
            node.update(value_type="float32" if len(values) == 1 else f"float32[{len(values)}]",
                        value=values[0] if len(values) == 1 else values)
        elif code in (5, 6, 7, 8):
            values = list(struct.unpack("<" + str(size // 4) + "i", raw))
            node.update(value_type="int32" if len(values) == 1 else f"int32[{len(values)}]",
                        value=values[0] if len(values) == 1 else values)
        elif code == 10 and raw in (b"\0", b"\1", b"\xff"):
            node.update(value_type="bool", value=raw != b"\0")
        elif code in (9, 11, 12, 21):
            value = int.from_bytes(raw, "little")
            # Decimal strings keep 64-bit storage values exact in JSON clients.
            node.update(value_type=f"uint{size * 8}", value=str(value) if size > 4 else value)
        return node

    def string_value(self, code):
        raw, offset = self.string()
        node = dict(kind="string", code=code, offset=offset, raw=raw, value_type="uninterpreted")
        try:
            node.update(value_type="utf8", value=raw.decode("utf-8"))
        except UnicodeError:
            pass
        return node

    def inline_object(self, depth, tag):
        start = self.pos
        flag = self.uint(1)
        if flag == 0xFF:
            return dict(kind="null", code=tag, offset=start)
        if flag != 0:
            self.error("HBO_OBJECT_FLAG", "Inline object flag is unsupported", category="unsupported", offset=start)
        end = self.uint()
        old = self.boundary(end)
        name, name_offset = self.name()
        count = self.count(2)
        fields = []
        for _ in range(count):
            self.budget.claim_node(depth + 1)
            field_name, field_offset = self.name()
            code_offset = self.pos
            code = self.uint(1)
            fields.append(dict(name=field_name, name_offset=field_offset, code=code,
                               code_offset=code_offset, value=self.inline_value(code, depth + 1)))
        self.finish(old)
        return dict(kind="object", code=tag, offset=start, end=end, type_name=name,
                    type_name_offset=name_offset, fields=fields)

    def inline_value(self, code, depth):
        return self.emit(self._inline_value(code, depth))

    def _inline_value(self, code, depth):
        self.budget.claim_node(depth)
        if code in (0x12, 0x14):
            return self.inline_object(depth, code)
        if code in (0x11, 0x13):
            offset = self.pos
            declared_end = self.uint()
            count = self.count()
            # Primitive arrays use 0; object arrays written by the engine use an end offset.
            if declared_end and not self.pos <= declared_end <= self.limit:
                self.error("HBO_BOUNDARY", "Array end offset is outside its containing boundary")
            old = self.boundary(declared_end) if declared_end else None
            values = []
            for _ in range(count):
                values.append(self.inline_value(self.uint(1), depth + 1))
            if old is not None:
                self.finish(old)
            return dict(kind="array", code=code, offset=offset, declared_end=declared_end, items=values)
        if code == 0x10:
            return self.string_value(code)
        if code == 0:
            return dict(kind="null", code=code, offset=self.pos)
        return self.primitive(code)

    def typedef(self, *, table=False):
        self.budget.claim_node(0)
        index = self.uint()
        if index != 0xFFFFFFFF:
            if table or index >= len(self.registry):
                self.error("HBO_TYPE_REFERENCE", "Registry type index is unavailable")
            return self.registry[index]
        if len(self.registry) >= self.limits.max_types:
            self.error("HBO_TYPE_LIMIT", "Registry type count exceeds the limit", category="policy")
        name, offset = self.name()
        fields = []
        count = self.count()
        for _ in range(count):
            self.budget.claim_node(0)
            field_name, name_offset = self.name()
            code_offset = self.pos
            fields.append(dict(name=field_name, name_offset=name_offset, code=self.uint(), code_offset=code_offset))
        definition = dict(index=len(self.registry), type_name=name, type_name_offset=offset, fields=fields)
        self.registry.append(definition)
        return definition

    def registry_fields(self, definition, depth, *, start, end=None):
        fields = []
        for field in definition["fields"]:
            self.budget.claim_node(depth + 1)
            fields.append(dict(field, value=self.registry_value(field["code"], depth + 1)))
        return dict(kind="object", offset=start, end=end, type_index=definition["index"],
                    type_name=definition["type_name"], type_name_offset=definition["type_name_offset"], fields=fields)

    def registry_object(self, depth):
        start = self.pos
        end = self.uint()
        if end == 0:
            return dict(kind="null", offset=start)
        old = self.boundary(end)
        result = self.registry_fields(self.typedef(), depth, start=start, end=end)
        self.finish(old)
        return result

    def registry_value(self, code, depth):
        return self.emit(self._registry_value(code, depth))

    def _registry_value(self, code, depth):
        self.budget.claim_node(depth)
        if code in (0x12, 0x14):
            return self.registry_object(depth)
        if code in (0x11, 0x13):
            offset = self.pos
            count = self.count()
            values = []
            if code == 0x11 and count:
                definition = self.typedef()
                for _ in range(count):
                    self.budget.claim_node(depth + 1)
                    values.append(self.emit(self.registry_fields(definition, depth + 1, start=self.pos)))
            else:
                for _ in range(count):
                    self.budget.claim_node(depth + 1)
                    values.append(self.emit(self.registry_object(depth + 1)))
            return dict(kind="array", code=code, offset=offset, items=values)
        if code == 0x10:
            return self.string_value(code)
        return self.primitive(code)

    def parse(self):
        if self.uint() != MAGIC:
            self.error("HBO_BAD_MAGIC", "Payload is not an HBO stream", offset=0)
        family, version = self.uint(), self.uint()
        if family not in (0, 1):
            self.error("HBO_ENCODING_UNSUPPORTED", f"Unknown HBO encoding family {family}", category="unsupported", offset=4)
        self.encoding = "inline" if family == 0 else "registry"
        self.sizes = _PRIMITIVE_SIZES[self.encoding]
        if family == 0:
            tag = self.uint(1)
            if tag != 0x12:
                self.error("HBO_ROOT_TAG", "Inline root must be an object", offset=12)
            tree = self.inline_value(tag, 0)
        else:
            tag = self.uint()
            if tag not in (0x12, 0x13):
                self.error("HBO_ROOT_TAG", "Registry root tag is unsupported", category="unsupported", offset=12)
            declared_types = self.count()
            if declared_types > self.limits.max_types:
                self.error("HBO_TYPE_LIMIT", "Declared registry types exceed the limit", category="policy")
            # Both a leading table and append-on-first-use definitions exist in the engine.
            if self.raw[self.pos:self.pos + 4] == b"\xff\xff\xff\xff":
                for _ in range(declared_types):
                    self.typedef(table=True)
                layout = "predeclared"
            else:
                layout = "inline_definitions"
            tree = self.registry_value(0x12, 0)
            if len(self.registry) != declared_types:
                # In the native layout this field is a preallocation hint, not a boundary.
                self.diagnostics.append(Diagnostic("HBO_TYPE_COUNT_HINT", "Registry preallocation hint differs from observed definitions",
                                                   severity="warning", category="inspection", offset=16))
            tree.update(registry_layout=layout, header_type_count=declared_types, root_tag=tag)
        if self.pos != len(self.raw):
            self.error("HBO_TRAILING_BYTES", "Uninterpreted bytes follow the root object; raw stream is preserved", category="unsupported")
        return Document(self.encoding, version, tree, tuple(self.registry), tuple(self.diagnostics))


def is_hbo(raw):
    return raw[:4] == MAGIC.to_bytes(4, "little")


def decode_hbo(raw, *, visitor=None, limits=None, cancel=None):
    """Decode a complete payload or raise USPPError with the failing offset.

    A visitor receives every value, children before parents, and returns what its
    parent stores for it (for example a record ID), so the tree need not fit in memory.
    """
    if not isinstance(raw, bytes):
        raise TypeError("raw must be bytes")
    budget = Budget(limits, cancel)
    if len(raw) > budget.limits.max_decode_bytes:
        fail("HBO_BYTE_LIMIT", "HBO payload exceeds the limit", category="policy", offset=0)
    return _Reader(raw, budget, visitor).parse()
