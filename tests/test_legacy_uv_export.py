import json
import importlib.util
import tempfile
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "universal_spp_plugin" / "lib" / "legacy_uv_export.py"
SPEC = importlib.util.spec_from_file_location("uspp_legacy_uv_export", MODULE_PATH)
legacy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(legacy)


class LegacyUvExportTests(unittest.TestCase):
    def test_expands_numbered_uv_tile_assets(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "layer.1002.png").write_bytes(b"two")
            (base / "layer.1001.png").write_bytes(b"one")
            manifest_path = base / "manifest.json"
            manifest_path.write_text(json.dumps({
                "assets": [{"request_id": "rf_layer", "path": "layer.png"}],
            }), encoding="utf-8")

            count = legacy.expand_manifest_uv_tiles(str(manifest_path))
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

        self.assertEqual(count, 2)
        self.assertEqual(
            [(a["uv_tile"], a["path"]) for a in manifest["assets"]],
            [(1001, "layer.1001.png"), (1002, "layer.1002.png")],
        )


if __name__ == "__main__":
    unittest.main()
