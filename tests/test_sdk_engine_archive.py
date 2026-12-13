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
