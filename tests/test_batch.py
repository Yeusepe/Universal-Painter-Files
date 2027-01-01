"""Packing many projects at once, and throwing away only what is stored elsewhere."""
import contextlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import batch, settings, trash  # noqa: E402
from engine.archive import Archive  # noqa: E402
from test_project_versions import settings_bytes  # noqa: E402


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.out = self.base / "out"
        for name in ("a.spp", "b ä.SPP", "in/c.spp"):
            self.project(name)
        (self.base / "notes.txt").write_text("no project")

    def project(self, name):
        path = self.base / name
        path.parent.mkdir(exist_ok=True)
        with h5py.File(path, "w") as file:
            file.create_dataset(settings.DATASET, data=np.frombuffer(settings_bytes(), "u1"))
        return path

    def run_batch(self, *inputs, **options):
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed):
            failed = batch.run(inputs, workers=2, **options)
        return failed, printed.getvalue()

    def files(self, folder=None):
        folder = folder or self.base
        return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())

    def test_folders_keep_their_layout(self):
        self.assertEqual(self.run_batch(self.base, folder=self.out)[0], 0)
        self.assertEqual(self.files(self.out), ["a.uspp", "b ä.uspp"])
        self.assertEqual(self.run_batch(self.base / "in", self.base / "a.spp")[0], 0)
        self.assertTrue((self.base / "in/c.uspp").exists() and (self.base / "a.uspp").exists())
        self.assertEqual(self.run_batch(self.base, folder=self.base / "all", recursive=True)[0], 0)
        self.assertEqual(self.files(self.base / "all"), ["a.uspp", "b ä.uspp", "in/c.uspp"])
        with Archive(self.base / "all/in/c.uspp") as archive:
            self.assertEqual(archive.version, "12.1.5")

    def test_one_failure_does_not_stop_the_others(self):
        (self.base / "a.spp").write_bytes(b"damaged")
        failed, printed = self.run_batch(self.base, self.base / "missing.spp", self.base / "notes.txt", folder=self.out)
        self.assertEqual((failed, self.files(self.out)), (3, ["b ä.uspp"]))
        self.assertEqual(printed.count("FAILED"), 3)
        self.assertIn("4 projects, 3 failed", printed)

    def test_two_projects_cannot_become_the_same_archive(self):
        failed, printed = self.run_batch(self.base / "a.spp", self.project("in/a.spp"), self.base / "a.spp", folder=self.out)
        self.assertEqual((failed, self.files(self.out)), (1, ["a.uspp"]))
        self.assertIn("already becomes", printed)

    def test_a_dry_run_changes_nothing(self):
        before = self.files()
        failed, printed = self.run_batch(self.base, folder=self.out, recycle_sources=True, dry_run=True)
        self.assertEqual((failed, self.files(), self.out.exists()), (0, before, False))
        self.assertIn(f"recycles {self.base / 'a.spp'}", printed)

    def test_existing_archives_stay_without_overwrite(self):
        kept = self.base / "a.uspp"
        kept.write_bytes(b"mine")
        self.assertEqual(self.run_batch(self.base / "a.spp", recycle_sources=True)[0], 1)
        self.assertEqual(kept.read_bytes(), b"mine")
        self.assertTrue((self.base / "a.spp").exists())

    def pack(self, recycle, compare=batch.compare):
        source, output = self.base / "a.spp", self.base / "a.uspp"
        output.write_bytes(b"previous")
        with mock.patch.object(batch, "recycle", recycle), mock.patch.object(batch, "compare", compare):
            batch._pack(source, output, True, True)

    def test_files_are_recycled_only_after_the_new_archive_is_checked(self):
        bin = []
        def recycle(path):
            bin.append((path.name, path.read_bytes()))
            path.unlink()
        source = (self.base / "a.spp").read_bytes()
        with self.assertRaisesRegex(ValueError, "not stored"):
            self.pack(recycle, compare=mock.Mock(side_effect=ValueError("not stored")))
        self.assertEqual((bin, (self.base / "a.uspp").read_bytes()), ([], b"previous"))
        self.pack(recycle)
        self.assertEqual(bin, [("a.uspp", b"previous"), ("a.spp", source)])
        with Archive(self.base / "a.uspp") as archive:
            self.assertEqual(archive.version, "12.1.5")

    def test_a_file_that_cannot_be_recycled_stays(self):
        with self.assertRaisesRegex(OSError, "no bin"):
            self.pack(mock.Mock(side_effect=OSError("no bin")))
        self.assertEqual((self.base / "a.uspp").read_bytes(), b"previous")
        self.assertEqual(self.files(), ["a.spp", "a.uspp", "b ä.SPP", "in/c.spp", "notes.txt"])

    def test_the_comparison_finds_a_changed_byte(self):
        source, packed, other = self.base / "a.spp", self.base / "a.uspp", self.project("other.spp")
        batch.pack(source, packed)
        batch.compare(source, packed)
        with h5py.File(other, "r+") as file:
            file[settings.DATASET][-1] ^= 1
        with self.assertRaisesRegex(ValueError, "not stored correctly"):
            batch.compare(other, packed)

    @unittest.skipUnless(sys.platform == "linux", "Other systems have one real Trash, which tests should not fill")
    def test_recycled_files_are_in_the_trash(self):
        script = "import sys; from engine.trash import recycle; recycle(sys.argv[1])"
        subprocess.run([sys.executable, "-c", script, str(self.base / "a.spp")], check=True, cwd=ROOT / "spp_downgrader",
                       env=os.environ | {"HOME": str(self.base), "XDG_DATA_HOME": str(self.base / "data")})
        self.assertFalse((self.base / "a.spp").exists())
        self.assertTrue(list(self.base.rglob("files/a.spp")))

    def test_a_missing_file_cannot_be_recycled(self):
        with self.assertRaises(OSError):
            trash.recycle(self.base / "missing.spp")


if __name__ == "__main__":
    unittest.main()
