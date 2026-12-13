"""Independent synthetic binary assemblers; not fixtures saved by Painter.

An object is (name, [(field_name, type_code, value), ...]); primitives and strings
use literal bytes. The builders write known framing and absolute end offsets.
"""
import struct

MAGIC = 0x1B7C2FDD


class InlineFixture:
    def __init__(self):
        self.data = bytearray(struct.pack("<III", MAGIC, 0, 81))

    def uint(self, value, size=4):
        self.data.extend(value.to_bytes(size, "little"))

    def string(self, value):
        value = value.encode("utf-8") if isinstance(value, str) else value
        self.uint(len(value))
        self.data.extend(value)

    def object(self, value):
        if value is None:
            self.data.append(255)
            return
        name, fields = value
        self.data.append(0)
        patch = len(self.data)
        self.uint(0)
        self.string(name)
        self.uint(len(fields), 2)
        for field_name, code, field_value in fields:
            self.string(field_name)
            self.value(code, field_value)
        struct.pack_into("<I", self.data, patch, len(self.data))

    def value(self, code, value):
        self.data.append(code)
        if code in (18, 20):
            self.object(value)
        elif code in (17, 19):
            patch = len(self.data)
            self.uint(0)
            self.uint(len(value))
            for item_code, item_value in value:
                self.value(item_code, item_value)
            if all(item_code in (18, 20) for item_code, _ in value):
                struct.pack_into("<I", self.data, patch, len(self.data))
        elif code == 16:
            self.string(value)
        elif code != 0:
            self.data.extend(value)

    def build(self, root):
        self.value(18, root)
        return bytes(self.data)


class RegistryFixture:
    def __init__(self, table=()):
        self.data = bytearray(struct.pack("<5I", MAGIC, 1, 91, 18, 0))
        self.types = {}
        for definition in table:
            self.typedef(definition)

    def uint(self, value):
        self.data.extend(struct.pack("<I", value))

    def string(self, value):
        value = value.encode("utf-8") if isinstance(value, str) else value
        self.uint(len(value))
        self.data.extend(value)

    def typedef(self, definition):
        name, fields = definition
        signature = (name, tuple((name, code) for name, code, _ in fields))
        if signature in self.types:
            self.uint(self.types[signature])
            return
        self.types[signature] = len(self.types)
        self.uint(0xFFFFFFFF)
        self.string(name)
        self.uint(len(fields))
        for field_name, code, _ in fields:
            self.string(field_name)
            self.uint(code)

    def object(self, definition):
        if definition is None:
            self.uint(0)
            return
        patch = len(self.data)
        self.uint(0)
        self.typedef(definition)
        self.fields(definition)
        struct.pack_into("<I", self.data, patch, len(self.data))

    def fields(self, definition):
        for _, code, value in definition[1]:
            self.value(code, value)

    def value(self, code, value):
        if code in (18, 20):
            self.object(value)
        elif code in (17, 19):
            self.uint(len(value))
            if code == 17 and value:
                self.typedef(value[0])
                for definition in value:
                    self.fields(definition)
            else:
                for definition in value:
                    self.object(definition)
        elif code == 16:
            self.string(value)
        else:
            self.data.extend(value)

    def build(self, root):
        self.object(root)
        struct.pack_into("<I", self.data, 16, len(self.types))
        return bytes(self.data)
