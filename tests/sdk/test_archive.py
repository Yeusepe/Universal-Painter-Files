"""The container: exact bytes in and out, and clear refusals for damaged or oversized files."""
import json
from pathlib import Path
import struct
import tempfile
import threading
import unittest
import warnings
import zipfile
from uspp import Archive, Limits, USPPError
from .fixtures import archive_file


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def assert_error(self, code, action):
        with self.assertRaises(USPPError) as caught:
            action()
        self.assertEqual(caught.exception.code, code, caught.exception)

    def codes(self, path):
        with Archive(path) as archive:
            return [problem.code for problem in archive.problems()]

    def test_members_and_datasets_read_back_exactly(self):
        path = archive_file(self.base, datasets={"raw": dict(data_file="raw.bin", size=5, unknown_field=[1])}, members={"raw.bin": b"\0data"})
        with Archive(path) as archive:
            self.assertEqual(archive.read_dataset("raw"), b"\0data")
            self.assertEqual(archive.datasets["raw"]["unknown_field"], [1])
            self.assertEqual(b"".join(archive.chunks("raw.bin")), b"\0data")
            self.assertEqual(archive.problems(), [])
            self.assert_error("DATASET_MISSING", lambda: archive.read_dataset("absent"))
            self.assert_error("MEMBER_MISSING", lambda: archive.read("absent"))
        path.unlink()  # Nothing may keep the file open.

    def test_unreadable_files_are_refused_and_released(self):
        good = archive_file(self.base).read_bytes()
        for index, raw in enumerate((b"", b"not a zip", good[:-30], good[len(good) // 2:])):
            path = self.base / f"bad-{index}.uspp"
            path.write_bytes(raw)
            with self.subTest(index=index):
                self.assert_error("ARCHIVE_INVALID" if index < 3 else "MEMBER_UNREADABLE", lambda: Archive(path))
                path.unlink()

    def test_malformed_documents_are_refused(self):
        for index, (name, raw, code) in enumerate((
                ("manifest.json", b"{", "JSON_INVALID"), ("manifest.json", b"[]", "JSON_INVALID"), ("manifest.json", b"\xff", "JSON_INVALID"),
                ("manifest.json", b"[" * 100_000, "JSON_INVALID"), ("datasets.json", b'{"a": 1}', "JSON_INVALID"),
                ("manifest.json", b'{"format_version": 4}', "VERSION_UNSUPPORTED"), ("manifest.json", b'{"format_version": "3"}', "VERSION_UNSUPPORTED"))):
            path = self.base / f"{index}.uspp"
            with zipfile.ZipFile(path, "w") as target:
                for member, data in {"manifest.json": b'{"format_version": 2}', "datasets.json": b"{}", name: raw}.items():
                    target.writestr(member, data)
            with self.subTest(index=index):
                self.assert_error(code, lambda: Archive(path))

    def test_duplicate_names_and_limits(self):
        path = archive_file(self.base, members={"zeros": b"\0" * 1_000_000})
        for limits in (Limits(max_total_bytes=1000), Limits(max_json_bytes=8)):
            self.assert_error("LIMIT", lambda: Archive(path, limits=limits))
        with Archive(path, limits=Limits(max_read_bytes=1000)) as archive:
            self.assert_error("LIMIT", lambda: archive.read("zeros"))
            self.assertEqual(sum(map(len, archive.chunks("zeros"))), 1_000_000)
        with warnings.catch_warnings(), zipfile.ZipFile(path, "a") as target:
            warnings.simplefilter("ignore")
            target.writestr("manifest.json", "{}")
        self.assert_error("ARCHIVE_INVALID", lambda: Archive(path))
        for value in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                Limits(max_nodes=value)

    def test_a_huge_directory_is_refused_before_it_is_parsed(self):
        path = self.base / "many.uspp"
        with zipfile.ZipFile(path, "w") as target:
            for index in range(2000):
                target.writestr(f"member-{index}", b"")
        self.assert_error("LIMIT", lambda: Archive(path, limits=Limits(max_json_bytes=70_000)))

    def test_problems_find_damage_missing_data_and_changed_rasters(self):
        path = archive_file(self.base, datasets={"a": dict(data_file="absent"), "b": dict(data_file="b.bin", size=9), "c": {}}, members={"b.bin": b"b"})
        self.assertEqual(self.codes(path), ["MEMBER_MISSING", "SIZE_MISMATCH", "MEMBER_MISSING"])
        damaged = archive_file(self.base, name="damaged.uspp")
        damaged.write_bytes(damaged.read_bytes().replace(b"opaque extension", b"broken extension", 1))
        self.assertEqual(self.codes(damaged), ["MEMBER_UNREADABLE"])
        rasters = archive_file(self.base, name="rasters.uspp", rasters=True)
        self.assertEqual(self.codes(rasters), [])
        with Archive(rasters) as archive:
            asset = archive.json("raster/manifest.json")["assets"][0]["archive_path"]
            changed = archive.write(self.base / "changed.uspp", {asset: b"different"})
            malformed = archive.write(self.base / "malformed.uspp", {"raster/manifest.json": b'{"assets": [1]}'})
        self.assertEqual(self.codes(changed), ["HASH_MISMATCH"])
        self.assertEqual(self.codes(malformed), ["JSON_INVALID"])

    def test_a_member_with_a_false_size_is_reported(self):
        path = archive_file(self.base)
        raw = bytearray(path.read_bytes())
        entry = raw.rfind(b"PK\x01\x02", 0, raw.rfind(b"unknown/retained.dat"))
        size, = struct.unpack_from("<I", raw, entry + 24)
        struct.pack_into("<I", raw, entry + 24, size + 1)
        path.write_bytes(raw)
        self.assertEqual(self.codes(path), ["MEMBER_UNREADABLE"])

    def test_write_changes_only_what_it_was_given(self):
        path = archive_file(self.base, members={"empty/": b"", "stored": b"x" * 100})
        original = path.read_bytes()
        with Archive(path) as archive:
            output = archive.write(self.base / "new.uspp", {"unknown/retained.dat": b"new", "added.bin": b"added"})
            for taken in (output, path):
                self.assert_error("OUTPUT_EXISTS", lambda: archive.write(taken))
        self.assertEqual(path.read_bytes(), original)
        with zipfile.ZipFile(path) as before, zipfile.ZipFile(output) as after:
            self.assertEqual(after.namelist(), before.namelist() + ["added.bin"])
            for old in before.infolist():
                new = after.getinfo(old.filename)
                self.assertEqual((new.date_time, new.compress_type, new.external_attr), (old.date_time, old.compress_type, old.external_attr))
                self.assertEqual(after.read(new), b"new" if old.filename == "unknown/retained.dat" else before.read(old))

    def test_failed_and_cancelled_writes_leave_nothing(self):
        path = archive_file(self.base)
        path.write_bytes(path.read_bytes().replace(b"opaque extension", b"broken extension", 1))
        with Archive(path) as archive:
            self.assert_error("MEMBER_UNREADABLE", lambda: archive.write(self.base / "out.uspp"))
        cancel = threading.Event()
        with Archive(archive_file(self.base, name="good.uspp"), cancel=cancel) as archive:
            cancel.set()
            self.assert_error("CANCELLED", lambda: archive.write(self.base / "out.uspp"))
            self.assert_error("CANCELLED", archive.problems)
        self.assertFalse((self.base / "out.uspp").exists())


if __name__ == "__main__":
    unittest.main()
