"""Object streams: both framings read and write the same objects, and broken ones are refused."""
from pathlib import Path
import struct
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import hbo  # noqa: E402
from engine.hbo import Field, Object  # noqa: E402


def obj(type, /, **fields):
    """An object with these fields. Plain numbers are uids; (code, number) is any other primitive."""
    made = []
    for name, value in fields.items():
        code = 18 if value is None or isinstance(value, Object) else 19 if isinstance(value, list) else \
            10 if isinstance(value, bool) else 12 if isinstance(value, int) else 16
        if isinstance(value, tuple):
            code, value = value
        if isinstance(value, int):
            value = int(value).to_bytes(hbo.REGISTRY_SIZES[code], "little")
        made.append(Field(name, code, value.encode() if isinstance(value, str) else value))
    return Object(type, made)


def tree(value):
    """Something that can be compared."""
    if isinstance(value, Object):
        return value.type, [(field.name, field.code, tree(field.value)) for field in value.fields]
    if isinstance(value, Field):
        return value.code, tree(value.value)
    return [tree(item) for item in value] if isinstance(value, (list, hbo.Rows)) else value


def text(value):
    return struct.pack("<I", len(value)) + value


class HBOTests(unittest.TestCase):
    def test_both_framings_keep_every_value(self):
        child = obj("Child", enabled=True)
        root = obj("Root", number=(1, b"\0\0\xa0\x3f"), text=b"\xff\0bytes", child=child, nothing=None,
                   children=[child, None, obj("Child", enabled=False)], shared=(17, [child, child]), empty=[])
        for registry, version in ((True, 91), (False, 81)):
            with self.subTest(registry=registry):
                read = hbo.read(hbo.write(root, registry, version))
                self.assertEqual((tree(read[0]), *read[1:]), (tree(root), registry, version))

    def test_the_bytes_are_painters(self):
        root = obj("T", a=(9, 7))
        self.assertEqual(hbo.write(root, True, 91), struct.pack("<5I", 0x1B7C2FDD, 1, 91, 18, 1) + struct.pack(
            "<II", 50, 0xFFFFFFFF) + text(b"T") + struct.pack("<I", 1) + text(b"a") + struct.pack("<II", 9, 7))
        self.assertEqual(hbo.write(root, False, 81), struct.pack("<3IBBI", 0x1B7C2FDD, 0, 81, 18, 0, 39) + text(b"T")
                         + b"\1\0" + text(b"a") + b"\x09" + struct.pack("<Q", 7))

    def test_deeply_nested_objects_convert(self):
        root = obj("Deep", kept="value")
        for _ in range(30):
            root = obj("Deep", child=root)
        for registry in (True, False):
            self.assertEqual(len(list(hbo.walk(hbo.read(hbo.write(root, registry, 81))[0]))), 31)

    def test_truncated_streams_are_refused(self):
        root = obj("Root", child=obj("Child", number=(5, 12345)), items=[Field("", 5, struct.pack("<I", 1))], text="opaque")
        raw = hbo.write(root, False, 81)
        for size in range(12, len(raw)):
            with self.assertRaisesRegex(ValueError, "Unexpected EOF|exceeds limit"):
                hbo.read(raw[:size])
        for framing in (0, 1, 2):
            with self.assertRaises(ValueError):
                hbo.read(struct.pack("<III", 0x1B7C2FDD, framing, 91))

    def test_unknown_primitives_are_never_guessed(self):
        for value in ((254, b"unknown"), [Field("", 254, b"unknown")]):
            with self.assertRaises(hbo.UnknownPrimitive) as caught:
                hbo.read(hbo.write(obj("Type", payload=value), False, 81))
            self.assertEqual(caught.exception.code, 254)

    def test_text_that_looks_like_a_type_declares_nothing(self):
        fake = struct.pack("<I", 0xFFFFFFFF) + text(b"FakeType") + struct.pack("<I", 0)
        root = obj("ActualRoot", opaque=fake, child=obj("Child"))
        raw = hbo.write(root, True, 91)
        self.assertEqual(tree(hbo.read(raw)[0]), tree(root))
        at = raw.index(struct.pack("<I", 0xFFFFFFFF) + text(b"Child"))
        with self.assertRaisesRegex(ValueError, "Type index out of range: 1"):
            hbo.read(raw[:at] + struct.pack("<I", 1))

    def test_large_arrays_are_limited(self):
        for registry in (True, False):
            raw = hbo.write(obj("Root", child=obj("Box", items=[obj("Child"), obj("Child")])), registry, 81)
            with mock.patch.object(hbo, "MAX_ITEMS", 1), self.assertRaisesRegex(ValueError, "count 2 exceeds limit 1"):
                hbo.read(raw)
            self.assertEqual(len(hbo.read(raw)[0].objects("child")[0].objects("items")), 2)


if __name__ == "__main__":
    unittest.main()
