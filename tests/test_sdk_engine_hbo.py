"""Check the SDK against existing engine writers; no Painter fidelity is inferred."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from uspp.hbo import Document
from engine import hbo
from test_hbo import obj, tree


def stored(document, record=0):
    """The SDK's view in the shape of the engine tests, with every value as its stored bytes."""
    def value(code, position, child):
        found = document.value(code, position, child, lambda record: stored(document, record)) if 17 <= code <= 20 else None
        start = position + 4 if code == 16 else position
        return found if 17 <= code <= 20 else document.raw[start:document._skip(code, position, child)[0]]
    return document.type(record), [(name, place[0], value(*place)) for name, *place in document.fields(record)]


class EngineHBODecoderTests(unittest.TestCase):
    def test_the_sdk_reads_what_the_engine_writes(self):
        child = obj("Child", enabled=True)
        root = obj("Root", number=(1, b"\0\0\xa0\x3f"), text=b"\xff\0bytes", children=[child, child], child=child)
        for registry, version in ((False, 81), (True, 91)):
            with self.subTest(registry=registry):
                document = Document(hbo.write(root, registry, version))
                self.assertEqual((document.registry, stored(document)), (registry, tree(root)))

    def test_deeply_nested_objects_open(self):
        root = obj("Deep")
        for _ in range(30):
            root = obj("Deep", child=root)
        self.assertEqual(len(list(Document(hbo.write(root, True, 91)).objects())), 31)


if __name__ == "__main__":
    unittest.main()
