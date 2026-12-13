"""Object streams: exact values and places, and no crash on damaged input."""
import json
from pathlib import Path
import random
import struct
import unittest
from uspp import Limits, RawValue, USPPError
from uspp.hbo import INLINE, REGISTRY, Document
from .hbo_fixtures import InlineFixture, RegistryFixture

ROOT = Path(__file__).resolve().parents[2]


def tree(document, record=0):
    """The whole document as nested (type, [(field, value), ...])."""
    return document.type(record), [(name, document.value(*place, lambda child: tree(document, child))) for name, *place in document.fields(record)]


def simple_root():
    return ("Root", [("number", 1, struct.pack("<f", 1.25)), ("binary", 16, b"\xff\x00text")])


class DocumentTests(unittest.TestCase):
    def assert_failure(self, raw, code, **limits):
        with self.assertRaises(USPPError) as caught:
            Document(raw, limits=Limits(**limits))
        self.assertEqual(caught.exception.code, code, caught.exception)
        return caught.exception

    def test_both_encodings_keep_order_duplicates_nulls_and_unknown_bytes(self):
        root = ("Root", [("same", 1, struct.pack("<f", 1.25)), ("same", 16, b"\xff\x00binary"), ("text", 16, "é".encode()), ("empty", 18, ("", [])),
                         ("null", 18, None), ("flag", 10, b"\xff"), ("odd", 10, b"\x07"), ("raw", 15, bytes(8)), ("mask", 21, b"\xff" * 8),
                         ("pair", 6, struct.pack("<2i", -3, 4096))])
        expected = ("Root", [("same", 1.25), ("same", RawValue(16, b"\xff\x00binary")), ("text", "é"), ("empty", ("", [])), ("null", None),
                             ("flag", True), ("odd", RawValue(10, b"\x07")), ("raw", RawValue(15, bytes(8))), ("mask", 2**64 - 1), ("pair", [-3, 4096])])
        for builder in (InlineFixture, RegistryFixture):
            self.assertEqual(tree(Document(builder().build(root))), expected)
        self.assertEqual(tree(Document(InlineFixture().build(("Root", [("leaf", 0, None)])))), ("Root", [("leaf", None)]))

    def test_type_table_and_code_sizes_that_differ_between_encodings(self):
        root = ("Root", [("wide", 22, b"w" * 16), ("code9", 9, b"\1\0\0\0")])
        self.assertEqual(tree(Document(RegistryFixture(table=[root]).build(root))), ("Root", [("wide", RawValue(22, b"w" * 16)), ("code9", 1)]))
        self.assertEqual(tree(Document(InlineFixture().build(("Root", [("code9", 9, b"\1" + bytes(7))])))), ("Root", [("code9", 1)]))
        engine = json.loads((ROOT / "spp_downgrader/profiles/primitive_sizes.json").read_text("utf-8"))
        for name, sizes in (("inline", INLINE), ("registry", REGISTRY)):
            # Code 16 is always read as a string, before the table is consulted.
            self.assertEqual({str(code): size for code, size in sizes.items() if code}, {k: v for k, v in engine[name].items() if k != "16"})

    def test_arrays(self):
        item, shown = ("Item", [("x", 10, b"\x01")]), ("Item", [("x", True)])
        nested = ("Outer", [("items", 19, [(18, item), (18, item)]), ("after", 10, b"\x01")])
        inline = ("Root", [("objects", 19, [(18, item), (18, None), (18, nested), (18, item)]), ("values", 17, [(5, b"\1\0\0\0"), (16, b"text")]), ("end", 10, b"\0")])
        self.assertEqual(tree(Document(InlineFixture().build(inline))), ("Root", [
            ("objects", [shown, None, ("Outer", [("items", [shown, shown]), ("after", True)]), shown]), ("values", [1, "text"]), ("end", False)]))
        registry = ("Root", [("objects", 19, [item, None, item]), ("packed", 17, [item, item]), ("none", 17, []), ("end", 10, b"\0")])
        self.assertEqual(tree(Document(RegistryFixture().build(registry))), ("Root", [
            ("objects", [shown, None, shown]), ("packed", [shown, shown]), ("none", []), ("end", False)]))

    def test_ids_are_distinct_and_lead_back_even_when_objects_share_a_place(self):
        packed = ("Packed", [("first", 18, ("Child", []))])
        for root in (("Root", [("items", 17, [("Empty", [])] * 500)]), ("Root", [("items", 17, [packed] * 3)])):
            document = Document(RegistryFixture().build(root), "data")
            ids = [document.id(record) for record in document.objects()]
            self.assertEqual(len(set(ids)), len(ids))
            self.assertEqual([document.find(identity.partition("@")[2]) for identity in ids], list(document.objects()))
        for place in ("0:object:0", "x:object:0", "20:object:99", "", "20:array:0"):
            self.assertIsNone(document.find(place))

    def test_damage_is_reported_with_its_place(self):
        raw = InlineFixture().build(simple_root())
        self.assert_failure(raw + b"tail", "HBO_UNSUPPORTED")
        self.assert_failure(b"\0" + raw[1:], "HBO_INVALID")
        for offset, value, code in ((4, 99, "HBO_UNSUPPORTED"), (14, len(raw) + 1, "HBO_INVALID"), (14, len(raw) - 1, "HBO_INVALID")):
            bad = bytearray(raw)
            struct.pack_into("<I", bad, offset, value)
            self.assert_failure(bytes(bad), code)
        raw = RegistryFixture().build(simple_root())
        for offset, value in ((24, 100), (28, 0xFFFFFFFF)):
            bad = bytearray(raw)
            struct.pack_into("<I", bad, offset, value)
            self.assert_failure(bytes(bad), "HBO_INVALID")
        for builder in (InlineFixture, RegistryFixture):
            raw = builder().build(("Root", [("unknown", 23, b"arbitrary bytes"), ("later", 1, bytes(4))]))
            error = self.assert_failure(raw, "HBO_UNSUPPORTED")
            self.assertEqual(raw[error.where["offset"]:][:9], b"arbitrary")

    def test_every_truncation_and_random_change_is_an_ordinary_error(self):
        rng = random.Random(7913)
        root = ("Root", [*simple_root()[1], ("child", 18, simple_root())])
        for builder in (InlineFixture, RegistryFixture):
            original = builder().build(root)
            for size in range(len(original)):
                self.assert_failure(original[:size], "HBO_INVALID")
            for _ in range(2000):
                raw = bytearray(original)
                raw[rng.randrange(12, len(raw))] = rng.randrange(256)
                try:
                    tree(Document(bytes(raw), limits=Limits(max_nodes=1000)))
                except USPPError:
                    pass

    def test_limits(self):
        deep = ("Deep", [])
        for _ in range(127):
            deep = ("Deep", [("child", 18, deep)])
        for builder in (InlineFixture, RegistryFixture):
            raw = builder().build(deep)
            self.assertEqual(len(list(Document(raw, limits=Limits(max_depth=128)).objects())), 128)
            self.assert_failure(raw, "LIMIT", max_depth=64)
            self.assert_failure(raw, "LIMIT", max_nodes=5)
        self.assert_failure(RegistryFixture().build(("Root", [("items", 17, [("Empty", [])] * 50)])), "LIMIT", max_nodes=20)


if __name__ == "__main__":
    unittest.main()
