"""Painter's object streams ("HBO"), read into one tree and written back.

Painter 8 to 10 tag every value where it stands (inline framing). Painter 11 and newer declare each
type once and refer to it by number (registry framing). Both give the same tree: an Object has a
type and a list of Fields, and the code of a Field says what its value is.
"""
import struct
from types import NoneType

from .profile import read_json

MAGIC = struct.pack("<I", 0x1B7C2FDD)
STRING, OBJECTS, ARRAYS = 16, (18, 20), (17, 19)
SHARED_ARRAY = 17  # In registry framing its items share one type declaration.
NEW_TYPE = 0xFFFFFFFF
MAX_ITEMS = 1_000_000
INLINE_SIZES, REGISTRY_SIZES = ({int(code): size for code, size in read_json("primitive_sizes.json")[framing].items()}
                                for framing in ("inline", "registry"))


class UnknownPrimitive(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"Unknown HBO primitive type code {code}; its size is not in primitive_sizes.json")


class Field:
    """The value is bytes, an Object, None for a null object, or a list (or Rows) of array items.

    Array items are Objects or None. Other items, which only inline framing has, are nameless Fields.
    """
    __slots__ = ("name", "code", "value")

    def __init__(self, name, code, value):
        self.name, self.code, self.value = name, code, value

    @property
    def number(self):
        return int.from_bytes(self.value, "little")

    @property
    def text(self):
        return self.value.decode("utf-8", "replace")

    @property
    def objects(self):
        if self.code in ARRAYS:
            return [item for item in self.value if isinstance(item, Object)]
        return [self.value] if isinstance(self.value, Object) else []


class Object:
    __slots__ = ("type", "fields")

    def __init__(self, type, fields):
        self.type, self.fields = type, fields

    @property
    def shape(self):
        """What a type declaration says: the type, and the name and code of each field."""
        return self.type, tuple([(field.name, field.code) for field in self.fields])

    def field(self, name):
        return next((field for field in self.fields if field.name == name), None)

    def number(self, name):
        field = self.field(name)
        return field.number if field and field.value else None

    def text(self, name):
        field = self.field(name)
        return field.text if field else None

    def objects(self, name):
        field = self.field(name)
        return field.objects if field else []

    def set(self, name, code, value):
        """Replace a field where it stands, keeping its code, or add it at the end."""
        field = self.field(name)
        if field:
            field.value = value
        else:
            self.fields.append(Field(name, code, value))


class Rows:
    """An array of objects that hold only plain values. They stay one block of bytes until somebody looks at them.

    Most objects of a project are the points of its brush strokes, which no conversion changes.
    """
    __slots__ = ("shape", "count", "data", "items")

    def __init__(self, shape, count, data):
        self.shape, self.count, self.data, self.items = shape, count, data, None

    def __len__(self):
        return self.count

    def __iter__(self):
        if self.items is None:
            read, (type, members) = _Registry(self.data, 0), self.shape
            self.items = [Object(type, [Field(name, code, read.plain(code)) for name, code in members]) for _ in range(self.count)]
        return iter(self.items)

    def __getitem__(self, index):
        return list(self)[index]


def family(root, wanted=None):
    """Every object below root with its parent, parents first. Rows of a shape that is not wanted stay packed."""
    waiting = [(root, None)]
    while waiting:
        obj, parent = waiting.pop()
        yield obj, parent
        for field in obj.fields:
            if not isinstance(field.value, (bytes, NoneType)) and not (
                    wanted and isinstance(field.value, Rows) and not wanted(field.value.shape)):
                waiting.extend([(child, obj) for child in field.objects])


def walk(root):
    return (obj for obj, _ in family(root))


def is_hbo(data):
    return data[:4] == MAGIC


def read(data):
    """Return the root object, whether the framing is registry, and the data version."""
    if not is_hbo(data) or len(data) < 12:
        raise ValueError("Not an HBO stream")
    framing, version = struct.unpack_from("<II", data, 4)
    if framing > 1:
        raise ValueError(f"Unsupported HBO framing {framing}")
    try:
        return (_Registry if framing else _Inline)(data).root(), bool(framing), version
    except RecursionError:
        raise ValueError("The HBO objects are nested too deeply") from None


class _Reader:
    sizes = {}

    def __init__(self, data, at=12):
        self.data, self.at, self.types = data, at, []

    def take(self, size):
        start, self.at = self.at, self.at + size
        if self.at > len(self.data):
            raise ValueError("Unexpected EOF in an HBO stream")
        return self.data[start:self.at]

    def number(self, size=4):
        return int.from_bytes(self.take(size), "little")

    def text(self):
        return self.take(self.number()).decode("utf-8", "replace")

    def count(self):
        count, limit = self.number(), min(MAX_ITEMS, len(self.data) - self.at)
        if count > limit:
            raise ValueError(f"Array item count {count} exceeds limit {limit}")
        return count

    def plain(self, code):
        if code == STRING:
            return self.take(self.number())
        if code not in self.sizes:
            raise UnknownPrimitive(code)
        return self.take(self.sizes[code])


class _Inline(_Reader):
    sizes = {0: 0} | INLINE_SIZES

    def root(self):
        if self.number(1) != 18:
            raise ValueError("The inline HBO stream does not start with an object")
        return self.object()

    def object(self):
        if self.number(1) == 0xFF:
            return None
        self.take(4)  # Where the object ends.
        return Object(self.text(), [Field(self.text(), *self.value()) for _ in range(self.number(2))])

    def value(self):
        code = self.number(1)
        if code in OBJECTS:
            return code, self.object()
        if code in ARRAYS:
            self.take(4)  # Where the array ends.
            return code, [self.item() for _ in range(self.count())]
        return code, self.plain(code)

    def item(self):
        code, value = self.value()
        return value if code in OBJECTS else Field("", code, value)


class _Registry(_Reader):
    sizes = REGISTRY_SIZES

    def root(self):
        if self.number() not in (18, 19):
            raise ValueError("The registry HBO stream does not start with an object")
        declared = self.number()
        if self.data[self.at:self.at + 4] == struct.pack("<I", NEW_TYPE):  # The types may also come first.
            for _ in range(declared):
                self.type()
        return self.object()

    def type(self):
        index = self.number()
        if index == NEW_TYPE:
            index = len(self.types)
            self.types.append((self.text(), tuple([(self.text(), self.number()) for _ in range(self.number())])))
        if index >= len(self.types):
            raise ValueError(f"Type index out of range: {index}")
        return self.types[index]

    def object(self):
        return self.body(self.type()) if self.number() else None  # Where the object ends; 0 is null.

    def body(self, type):
        name, members = type
        return Object(name, [Field(member, code, self.value(code)) for member, code in members])

    def value(self, code):
        if code in OBJECTS:
            return self.object()
        if code in ARRAYS:
            count = self.count()
            if code != SHARED_ARRAY or not count:
                return [self.object() for _ in range(count)]
            shape = self.type()
            sizes = [None if member == STRING else self.sizes.get(member) for _, member in shape[1]]
            if None not in sizes:
                return Rows(shape, count, self.take(count * sum(sizes)))
            return [self.body(shape) for _ in range(count)]
        return self.plain(code)


def write(root, registry, version):
    return bytes((_RegistryWriter if registry else _InlineWriter)(root, version).data)


class _Writer:
    def __init__(self, root, version):
        self.data, self.types = bytearray(MAGIC + struct.pack("<II", self.framing, version)), {}
        self.root(root)

    def number(self, value):
        self.data += struct.pack("<I", value)

    def bytes(self, value):
        self.number(len(value))
        self.data += value

    def end(self, start):
        """Fill in where something ends, in the four bytes reserved for that at start."""
        struct.pack_into("<I", self.data, start, len(self.data))


class _InlineWriter(_Writer):
    framing = 0

    def root(self, root):
        self.value(18, root)

    def value(self, code, value):
        self.data.append(code)
        if code in OBJECTS:
            self.object(value)
        elif code in ARRAYS:
            start = len(self.data)
            self.number(0)
            self.number(len(value))
            for item in value:
                if isinstance(item, Field):
                    self.value(item.code, item.value)
                else:  # Painter reads objects that have a uid in another way than plain values.
                    self.value(18 if not item or not item.fields or item.field("uid") else 20, item)
            if not any(isinstance(item, Field) for item in value):
                self.end(start)
        elif code == STRING:
            self.bytes(value)
        else:
            self.data += value.ljust(8, b"\0") if code == 9 else value  # Code 9 is 4 bytes in registry framing.

    def object(self, obj):
        if obj is None:
            self.data.append(0xFF)
            return
        self.data.append(0)
        start = len(self.data)
        self.number(0)
        self.bytes(obj.type.encode())
        self.data += struct.pack("<H", len(obj.fields))
        for field in obj.fields:
            self.bytes(field.name.encode())
            self.value(field.code, field.value)
        self.end(start)


class _RegistryWriter(_Writer):
    framing = 1

    def root(self, root):
        self.number(18)
        self.number(0)
        self.object(root)
        struct.pack_into("<I", self.data, 16, len(self.types))

    def type(self, shape):
        if shape in self.types:
            self.number(self.types[shape])
            return
        self.types[shape] = len(self.types)
        type, members = shape
        self.number(NEW_TYPE)
        self.bytes(type.encode())
        self.number(len(members))
        for name, code in members:
            self.bytes(name.encode())
            self.number(code)

    def object(self, obj):
        start = len(self.data)
        self.number(0)
        if obj is not None:
            self.type(obj.shape)
            self.fields(obj)
            self.end(start)

    def fields(self, obj):
        for field in obj.fields:
            self.value(field.code, field.value)

    def value(self, code, value):
        if code in OBJECTS:
            self.object(value)
        elif code in ARRAYS:
            self.number(len(value))
            if isinstance(value, Rows) and value.items is None:
                self.type(value.shape)
                self.data += value.data
            elif code == SHARED_ARRAY and value:
                shape = value[0].shape
                self.type(shape)
                for item in value:
                    if item.shape != shape:
                        raise ValueError(f"The {item.type} items of one array differ in their fields")
                    self.fields(item)
            else:
                for item in value:
                    self.object(item)
        elif code == STRING:
            self.bytes(value)
        else:
            self.data += value
