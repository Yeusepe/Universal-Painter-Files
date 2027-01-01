"""Building projects for older versions out of an archive."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import hbo, settings  # noqa: E402
from engine.archive import CAPTURES, Archive  # noqa: E402
from engine.bitmap import IMAGES, TOC, Bitmap, read_toc  # noqa: E402
from engine.build import _Conversion, build  # noqa: E402
from engine.pack import pack  # noqa: E402
from engine.profile import load  # noqa: E402
from test_hbo import obj  # noqa: E402
from test_project_versions import settings_bytes  # noqa: E402
from test_raster_resources import png  # noqa: E402

DOCUMENT = "paint/document.bin"
RED = png(1, 1, 6, [255, 0, 0, 255])


class BuildTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def archive(self, *changes, **datasets):
        """A packed project. Each change is (member of the archive, new content)."""
        project, packed, changed = (self.base / name for name in ("project.spp", "packed.uspp", "changed.uspp"))
        with h5py.File(project, "w") as file:
            for name, data in ({settings.DATASET: settings_bytes()} | datasets).items():
                file.create_dataset(name, data=np.frombuffer(data, "u1"), chunks=(len(data),), maxshape=(None,))
        pack(project, packed)
        with zipfile.ZipFile(packed) as old, zipfile.ZipFile(changed, "w") as new:
            contents = {name: old.read(name) for name in old.namelist()} | dict(changes)
            for name, data in contents.items():
                new.writestr(name, data)
        return changed

    def captured(self, assets, requests=("a",), **more):
        """An archive with the captures of these requests, and one image."""
        requests = [{"id": name, "target": "12", "scope": "layer", "layer_uid": 1} for name in requests]
        assets = [{"archive_path": "raster/red.png", "mime": "image/png"} | asset for asset in assets]
        return self.archive((CAPTURES, json.dumps({"version": 1, "requests": requests, "assets": assets} | more)), ("raster/red.png", RED))

    def conversion(self, path, target="10"):
        with Archive(path) as archive:
            return _Conversion(archive, load("12.1", target), target)

    def test_an_unchanged_build_ignores_captures(self):
        output = self.base / "exact.spp"
        build(self.captured([{"request_id": "a", "archive_path": None}]), output)
        with h5py.File(output) as file:
            self.assertEqual((list(file), file[settings.DATASET][()].tobytes()), ([settings.DATASET], settings_bytes()))

    def test_the_texture_cache_is_left_out(self):
        path = self.archive(**{"texture-cache/1/list": b"CACHE", "paint/other.bin": b"other"})
        with zipfile.ZipFile(path) as archive:
            self.assertNotIn(b"CACHE", [archive.read(name) for name in archive.namelist()])
            listed = {name: archive.read(name) for name in archive.namelist()}
        structure = json.loads(listed["structure.json"])  # Like 0.1.17, whose archives still list it.
        structure["children"]["texture-cache"]["children"]["1"]["children"]["list"] = {
            "type": "dataset", "path": "texture-cache/1/list", "shape": [5], "dtype": "uint8"}
        older = self.base / "older.uspp"
        with zipfile.ZipFile(older, "w") as archive:
            for name, data in (listed | {"structure.json": json.dumps(structure)}).items():
                archive.writestr(name, data)
        for source in (path, older):
            build(source, self.base / "same.spp")
            with h5py.File(self.base / "same.spp") as file:
                self.assertEqual(file["paint/other.bin"][()].tobytes(), b"other")
                self.assertEqual(list(file["texture-cache/1"]), [])

    def test_a_changed_dataset_may_be_smaller_than_its_chunks(self):
        with_uuid = b"\0\0\0\7" + b"\0\0\0\x16" + "projectUUID".encode("utf-16-be") + b"\0\0\0\x1e\0" + bytes(900) + settings_bytes()[4:]
        output = self.base / "old.spp"
        build(self.archive(**{settings.DATASET: with_uuid}), output, profile=load("12.1", "10"), target="10")
        with h5py.File(output) as file:
            self.assertEqual(file[settings.DATASET][()].tobytes(), settings_bytes((10, 0, 0), (10, 0, 0)))

    def test_every_capture_must_be_a_png_in_the_archive(self):
        for assets in ([{"request_id": "a", "archive_path": None}], [{"request_id": "a", "mime": "image/jpeg"}]):
            with self.subTest(assets=assets), self.assertRaisesRegex(ValueError, "[Rr]equired raster capture"):
                self.conversion(self.captured(assets))

    def test_a_missing_capture_does_not_stop_the_conversion(self):
        """Painter projects that were never saved as universal files have none."""
        for assets, requests, kept in (([], ("a",), []), ([{"request_id": "other"}], ("a",), []), ([{"request_id": "a"}], ("a", "b"), ["a"])):
            with self.subTest(assets=assets), contextlib.redirect_stdout(io.StringIO()) as said:
                captures = self.conversion(self.captured(assets, requests)).captures
                self.assertEqual([request["id"] for request in captures.requests], kept)
                self.assertIn("1 raster fallback(s) are missing", said.getvalue())

    def test_captures_are_for_their_target_and_older_versions(self):
        path = self.captured([{"request_id": "a"}])
        for target, wanted in (("12", 1), ("8.3", 1), ("12.1", 0)):
            with Archive(path) as archive:
                self.assertEqual(len(_Conversion(archive, load("12.2", target), target).captures.assets), wanted)

    def test_unused_texture_sets_need_no_capture(self):
        path = self.captured([], skipped_requests=[{"request_id": "a", "reason": "unused_texture_set"}])
        self.assertEqual(self.conversion(path).captures.requests, [])

    def test_a_shared_image_is_stored_once(self):
        conversion = self.conversion(self.captured([{"request_id": "a", "uv_tile": 1001}, {"request_id": "b", "uv_tile": 1002}], ("a", "b")))
        self.assertEqual(len(conversion.bitmaps), 1)
        assets = conversion.captures.assets
        self.assertEqual((assets["a"][0]["uv_tile"], assets["b"][0]["uv_tile"]), (1001, 1002))
        self.assertEqual(assets["a"][0]["url"], assets["b"][0]["url"])

    def test_a_captured_layer_reaches_the_project(self):
        def layer(name):
            action = obj(name, uid=2, enabled=True)
            return obj("DataLayerColor", uid=1, actions=obj("DataStackActions", uid=3, items=[action]), maskActions=None)
        root = obj("DataDocument", materials=[obj("DataMaterial", uid=5, stacks=[obj(
            "DataMaterialStack", uid=6, stack=obj("DataStackLayers", uid=7, items=[layer("DataActionFancy")]))])])
        path, output = self.archive(**{DOCUMENT: hbo.write(root, True, 91)}), self.base / "old.spp"
        build(path, output, profile=load("12.1", "10"), target="10")
        with Archive(path) as archive:
            from engine.capture_plan import plan
            request, = plan(hbo.read(archive.data(DOCUMENT))[0], load("12.1", "10"), DOCUMENT, "10")
        path = self.archive((CAPTURES, json.dumps({"version": 1, "requests": [request], "assets": [
            {"request_id": request["id"], "archive_path": "red.png", "channel": "basecolor"}]})), ("red.png", RED),
            **{DOCUMENT: hbo.write(root, True, 91)})
        build(path, output, profile=load("12.1", "10"), target="10")
        with h5py.File(output) as file:
            url, = read_toc(file[TOC][()].tobytes())[IMAGES]
            converted = hbo.read(file[DOCUMENT][()].tobytes())[0]
        self.assertEqual([bitmap.text("urlToBitmapRes") for bitmap in hbo.walk(converted) if bitmap.type == "DataBitmap"], [url])

    def test_a_failure_keeps_the_previous_project(self):
        output = self.base / "previous.spp"
        output.write_bytes(b"previous")
        path = self.captured([{"request_id": "a"}])
        with mock.patch.object(Bitmap, "store", side_effect=RuntimeError("cannot store")), self.assertRaisesRegex(RuntimeError, "cannot store"):
            build(path, output, profile=load("12.1", "10"), target="10")
        self.assertEqual(output.read_bytes(), b"previous")
        self.assertEqual(list(self.base.glob(".uspp-*")), [])

    def test_painter_8_does_not_get_newer_substance_graphs(self):
        try:
            import py7zr
        except ImportError:
            self.skipTest("optional py7zr is not installed")
        bundles = {}
        for name, version in (("new", 9), ("old", 6)):
            (self.base / "graph.sbsasm").write_bytes(b"SBAM\0\0" + bytes([version, 0]))
            with py7zr.SevenZipFile(self.base / name, "w") as bundle:
                bundle.write(self.base / "graph.sbsasm", "graph.sbsasm")
            bundles[f"resources/{name}.sbsar"] = (self.base / name).read_bytes()
        path = self.archive(**bundles)
        self.assertEqual(self.conversion(path, "8.1").unreadable_graphs, {"new.sbsar"})
        self.assertEqual(self.conversion(path, "9").unreadable_graphs, set())


if __name__ == "__main__":
    unittest.main()
