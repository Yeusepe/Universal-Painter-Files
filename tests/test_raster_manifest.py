"""Captured images inside a .uspp archive."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine.archive import BUDGET, CAPTURES, add_captures, summarize  # noqa: E402


class CaptureManifestTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, data in (("a.png", b"same"), ("b.bin", b"same"), ("c.png", b"other")):
            (self.base / name).write_bytes(data)

    def add(self, assets, requests=("r1",), budget=BUDGET, **more):
        manifest = {"requests": [{"id": name} for name in requests], "assets": assets} | more
        (self.base / "manifest.json").write_text(json.dumps(manifest), "utf-8")
        with zipfile.ZipFile(self.base / "out.uspp", "w") as archive:
            return add_captures(archive, self.base, budget)

    def test_equal_images_are_stored_and_counted_once(self):
        captures = self.add([{"request_id": "r1", "path": "a.png"}, {"request_id": "r2", "path": "b.bin", "mime": "image/png"}],
                            ("r1", "r2"), budget=4)
        with zipfile.ZipFile(self.base / "out.uspp") as archive:
            member, = {asset["archive_path"] for asset in captures["assets"]}
            self.assertEqual(sorted(archive.namelist()), sorted([member, CAPTURES]))
            self.assertEqual(archive.read(member), b"same")
            self.assertEqual(json.loads(archive.read(CAPTURES)), captures)

    def test_a_missing_image_or_a_reported_failure_stops(self):
        wanted, other = {"request_id": "r1", "path": "a.png"}, {"request_id": "r1", "path": "c.png"}
        for assets, options in (([], {}), ([wanted | {"path": "missing.png"}], {}), ([{"request_id": "r1"}], {}),
                                ([wanted], {"budget": 3}), ([wanted, other], {"budget": 4}),
                                ([wanted], {"warnings": ["another channel failed"]})):
            with self.subTest(assets=assets, options=options), self.assertRaises((ValueError, FileNotFoundError)):
                self.add(assets, **options)

    def test_texture_sets_that_no_mesh_uses_need_no_image(self):
        skipped = [{"request_id": name, "reason": "unused_texture_set"} for name in ("old_body", "old_eyes")]
        captures = self.add([{"request_id": "body", "path": "a.png"}], ("old_body", "old_eyes", "body"), skipped_requests=skipped)
        summary = summarize(captures, captures["requests"])
        self.assertEqual((summary["raster_request_count"], summary["raster_available"]), (1, True))
        self.assertFalse(summarize(captures, captures["requests"][:2])["raster_required"])

    def test_the_summary_names_what_is_missing(self):
        captures = {"assets": [{"request_id": "r1"}], "skipped_requests": [{"request_id": "r2", "reason": "capture_failed"}]}
        summary = summarize(captures, [{"id": "r1"}, {"id": "r2"}])
        self.assertTrue(summary["raster_required"])
        self.assertFalse(summary["raster_available"])
        self.assertEqual(summary["missing_raster_fallbacks"], [{"id": "r2"}])
        self.assertFalse(summarize(captures, [])["raster_required"])


if __name__ == "__main__":
    unittest.main()
