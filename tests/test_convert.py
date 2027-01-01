"""The command line that the plugin and the SDK run."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import settings  # noqa: E402
from test_project_versions import settings_bytes  # noqa: E402


class CommandLineTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source, self.archive = self.base / "any name.spp", self.base / "project.uspp"
        with h5py.File(self.source, "w") as file:
            file.create_dataset(settings.DATASET, data=np.frombuffer(settings_bytes(), "u1"))

    def run_tool(self, *arguments, code=0, **environment):
        result = subprocess.run([sys.executable, str(ROOT / "spp_downgrader/uspp_tool.py"), *map(str, arguments)],
                                env=os.environ | {"PYTHONIOENCODING": "utf-8"} | environment, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def saved_version(self, path):
        with h5py.File(path) as file:
            return tuple(settings.read_version(file[settings.DATASET][()].tobytes()).values())

    def test_pack_info_plan_and_build(self):
        self.assertIn("packed ->", self.run_tool("pack", self.source, "-o", self.archive).stdout)
        info = json.loads(self.run_tool("info", "--uspp", self.archive).stdout)
        self.assertEqual((info["created_version"], info["source_revision"]), ("12.1", "12.1.5"))
        self.assertEqual(info["supported_versions"], ["12.1", "12", "11", "10", "9", "8.1"])
        plan = json.loads(self.run_tool("plan", "--uspp", self.archive, "--target", "11.1").stdout)
        self.assertEqual((plan["direction"], plan["supported"], plan["blocked"]), ("downgrade", True, False))
        for target, version in (("12.1.0", (12, 1, 5)), ("13", (12, 1, 5)), ("12", (12, 0, 0)), ("11.1", (11, 0, 0)), ("8.3", (8, 1, 0))):
            with self.subTest(target=target):
                output = self.base / f"{target}.spp"
                self.assertIn("built ->", self.run_tool("build", "--uspp", self.archive, "--target", target, "-o", output).stdout)
                self.assertEqual(self.saved_version(output), version)
        self.assertEqual(self.saved_version(self.source), (12, 1, 5))

    def test_names_can_be_in_any_language(self):
        source, packed, output = (self.base / f"プロジェクト{suffix}" for suffix in (".spp", ".uspp", " 10.spp"))
        self.source.rename(source)
        for command in (("pack", source, "-o", packed), ("build", "--uspp", packed, "--target", "10", "-o", output),
                        ("batch", source, "-o", self.base / "出力")):
            self.assertIn("プロジェクト", self.run_tool(*command, PYTHONIOENCODING="cp1252").stdout)
        self.assertEqual(self.saved_version(output), (10, 0, 0))

    def test_convert_keeps_the_archive_only_when_asked(self):
        output, kept = self.base / "new.spp", self.base / "kept.uspp"
        self.run_tool("convert", self.source, "--target", "9", "-o", output)
        self.assertEqual(self.saved_version(output), (9, 0, 0))
        self.assertEqual(sorted(path.name for path in self.base.iterdir()), ["any name.spp", "new.spp"])
        self.run_tool("convert", self.source, "--target", "9", "-o", output, "--keep-uspp", kept)
        self.assertTrue(kept.exists())

    def test_problems_have_their_own_exit_codes(self):
        self.run_tool("pack", self.source, "-o", self.archive)
        output = self.base / "no.spp"
        self.assertIn("no conversion path", self.run_tool("build", "--uspp", self.archive, "--target", "7", "-o", output, code=3).stderr)
        with h5py.File(self.source, "w"):
            pass
        self.assertIn("created_version", self.run_tool("convert", self.source, "--target", "9", "-o", output, code=2).stderr)
        self.assertIn("ValueError: ", self.run_tool("convert", self.source, "--target", "9", "-o", self.source, code=1).stderr)
        self.assertFalse(output.exists())

    def test_progress_is_printed_on_request(self):
        for environment, shown in (({}, False), ({"USPP_PROGRESS": "1"}, True)):
            result = self.run_tool("convert", self.source, "--target", "9", "-o", self.base / "new.spp", **environment)
            self.assertEqual("__USPP_PROGRESS__\t" in result.stdout + result.stderr, shown)

    def test_raster_plan_lists_every_older_version(self):
        plan = json.loads(self.run_tool("raster-plan", self.source).stdout)
        self.assertEqual((plan["source_version"], plan["targets"]), ("12.1", ["12", "11", "10", "9", "8.1"]))
        self.assertEqual((plan["requests"], plan["warnings"]), ([], []))


if __name__ == "__main__":
    unittest.main()
