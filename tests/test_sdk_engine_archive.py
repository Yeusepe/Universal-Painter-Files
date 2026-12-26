"""Verify archive-core contracts against the current writer, without Painter."""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from uspp import Archive


class EngineArchiveTests(unittest.TestCase):
    def test_images_written_by_the_engine_come_back_exactly(self):
        sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "spp_downgrader")]
        from engine.bitmap import Bitmap
        from test_project_versions import settings_bytes
        from sdk.hbo_fixtures import RegistryFixture
        import pyspng
        import uspp
        from uspp.image import Image
        cases = [(8, 4, bytes(range(10, 26)), pyspng.c.SPNG_FMT_RGBA8),
                 (16, 4, bytes(range(32)), pyspng.c.SPNG_FMT_RGBA16),
                 (16, 1, bytes(range(8)), pyspng.c.SPNG_FMT_GA16)]
        for index, (depth, components, samples, layout) in enumerate(cases):
            with self.subTest(depth=depth, components=components), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                original = Image(2, 2, depth, components, "", samples, False, True, {}).to_png(alpha="straight")
                prepared = Bitmap(original, f"numeric-{index}")
                graph = RegistryFixture().build(("DataBitmap", [("urlToBitmapRes", 16, prepared.url.encode())]))
                with h5py.File(base / "image.spp", "w") as hf:
                    prepared.store(hf)
                    for name, raw in (("projectsettings.ini", settings_bytes()), ("paint/document.bin", graph)):
                        hf.create_dataset(name, data=np.frombuffer(raw, dtype="u1"))
                converter = uspp.Converter(ROOT / "spp_downgrader/uspp_tool.py")
                with uspp.open(base / "image.spp", converter=converter) as project:
                    reference, = project.references
                    asset = project.asset(reference.resource)
                    self.assertEqual(asset.read(), prepared.data)
                    exported = asset.export(base / "out.png", format="png", alpha="straight").read_bytes()
                np.testing.assert_array_equal(pyspng.c.spng_decode_image_bytes(exported, layout),
                                              pyspng.c.spng_decode_image_bytes(original, layout))

    def test_legacy_plan_detects_openpbr_through_explicit_payload_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "shader.uspp"
            with zipfile.ZipFile(source, "w") as zf:
                zf.writestr("manifest.json", json.dumps({"format_version": 2, "created_version": {"major": 12, "minor": 1}}))
                zf.writestr("datasets.json", json.dumps({"shaders/custom.shader": {"data_file": "payloads/shader.txt"}}))
                zf.writestr("payloads/shader.txt", "import lib-openpbr-common.glsl\n")
            result = subprocess.run([sys.executable, str(ROOT / "spp_downgrader/uspp_tool.py"),
                                     "plan", "--uspp", str(source), "--target", "10"],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            plan = json.loads(result.stdout)
            self.assertTrue(plan["lossy"])
            self.assertTrue(any("OpenPBR" in feature for feature in plan["lost_features"]))

    def test_shaders_only_use_what_the_target_has(self):
        sys.path.insert(0, str(ROOT / "spp_downgrader"))
        from engine import shaders
        source = (b"import lib-alpha-test.glsl\nvoid shade(V2F inputs) {\n"
                  b"  color1Output(vec4(getAbsorptionColor(tex, inputs.sparse_coord), 1.0));\n}\n")
        older = shaders.convert(source, (9, 0, 0)).decode()
        self.assertEqual(older.splitlines()[0], "import lib-alpha.glsl")
        self.assertIn("void uspp_color1Output(", older)
        self.assertLess(older.index("vec3 uspp_getAbsorptionColor("), older.index("void shade("))
        # Painter 9.1 has these functions, and refuses a shader that defines them again.
        self.assertNotRegex(older, r"\b(color1Output|getAbsorptionColor)\(")
        self.assertIsNone(shaders.convert(source, (9, 1, 0)))
        self.assertIsNone(shaders.convert(older.encode(), (9, 0, 0)), "converting again changes nothing")
        fallback = shaders.convert(b"import lib-openpbr-common.glsl\n", (8, 1, 0))
        self.assertIn(b"import lib-alpha.glsl", fallback)
        self.assertNotIn(b"lib-alpha-test", fallback)
        self.assertEqual(shaders.convert(b"import lib-openpbr-common.glsl\n"), shaders.LEGACY_OPENPBR)

    def test_the_plan_is_only_json_when_the_conversion_warns(self):
        sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "spp_downgrader")]
        from engine import hbo
        from test_hbo import obj
        from test_project_versions import settings_bytes
        hit = obj("DataDecalHitRect", uid=3, projectionMatrix=(14, bytes(64)), viewMatrix=(14, bytes(64)))
        with tempfile.TemporaryDirectory() as directory:
            source, tool = Path(directory) / "fill.spp", str(ROOT / "spp_downgrader/uspp_tool.py")
            with h5py.File(source, "w") as file:
                for name, data in (("projectsettings.ini", settings_bytes((12, 2, 0), (12, 2, 0))), ("paint/document.bin", hbo.write(hit, True, 91))):
                    file.create_dataset(name, data=np.frombuffer(data, "u1"))
            packed = str(Path(directory) / "fill.uspp")
            subprocess.run([sys.executable, tool, "pack", str(source), "-o", packed], check=True, capture_output=True, timeout=30)
            result = subprocess.run([sys.executable, tool, "plan", "--uspp", packed, "--target", "12"],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(json.loads(result.stdout)["direction"], "downgrade")
        self.assertIn("empty projection matrix", result.stderr)

    def test_images_that_painter_cannot_read_are_announced(self):
        sys.path.insert(0, str(ROOT / "spp_downgrader"))
        from engine import losses
        from engine.archive import Archive as EngineArchive
        jpeg = b"\0\0\0\x0c" + b"header" * 9 + b"\0\0\0\x0cjP  \r\n\x87\n"
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "images.uspp"
            names = {"resources/map": jpeg, "resources/plain.image": b"\0\0\0\x0clz4", "resources/.alg_meta/map": jpeg}
            with zipfile.ZipFile(source, "w") as zf:
                zf.writestr("manifest.json", json.dumps({"format_version": 2, "created_version": {"major": 12, "minor": 1}}))
                zf.writestr("datasets.json", json.dumps({name: {"data_file": f"payloads/{at}"} for at, name in enumerate(names)}))
                for at, data in enumerate(names.values()):
                    zf.writestr(f"payloads/{at}", data)
            with EngineArchive(str(source)) as archive:
                for target in ("8.1", "9"):
                    message, = losses.unreadable_images(archive, target)
                    self.assertTrue(message.startswith("1 baked maps"), message)
                self.assertEqual(losses.unreadable_images(archive, "9.1"), [])

    def test_sdk_reads_real_packer_output_from_synthetic_hdf5(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source, archive = base / "synthetic.spp", base / "packed.uspp"
            payload = b"\0original synthetic HDF5 data\xff"
            with h5py.File(source, "w") as hf:
                hf.create_dataset("paint/custom.bin", data=np.frombuffer(payload, dtype="u1"))
            result = subprocess.run([sys.executable, str(ROOT / "spp_downgrader/uspp_tool.py"),
                                     "pack", str(source), "-o", str(archive)],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with Archive(archive) as project:
                self.assertEqual(project.manifest["format_version"], 2)
                self.assertEqual(project.problems(), [])
                self.assertEqual(project.read_dataset("paint/custom.bin"), payload)

            # Valid reference names need not follow the legacy sanitized convention.
            relocated = base / "relocated.uspp"
            with zipfile.ZipFile(archive) as original, zipfile.ZipFile(relocated, "w") as rewritten:
                datasets = json.loads(original.read("datasets.json"))
                old_name = datasets["paint/custom.bin"]["data_file"]
                datasets["paint/custom.bin"]["data_file"] = "payloads/explicit-reference.bin"
                manifest = json.loads(original.read("manifest.json"))
                manifest["created_version"] = {"major": 12, "minor": 1}
                for member in original.infolist():
                    if member.filename == "datasets.json":
                        rewritten.writestr(member, json.dumps(datasets))
                    elif member.filename == "manifest.json":
                        rewritten.writestr(member, json.dumps(manifest))
                    else:
                        name = "payloads/explicit-reference.bin" if member.filename == old_name else member.filename
                        rewritten.writestr(name, original.read(member))
            output = base / "rebuilt.spp"
            result = subprocess.run([sys.executable, str(ROOT / "spp_downgrader/uspp_tool.py"),
                                     "build", "--uspp", str(relocated), "--target", "12.1", "-o", str(output)],
                                    capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with h5py.File(output, "r") as hf:
                self.assertEqual(bytes(hf["paint/custom.bin"][()]), payload)


if __name__ == "__main__":
    unittest.main()
