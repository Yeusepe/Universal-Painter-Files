"""Native exports must retain source bytes and earlier successful outputs."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import hbo, native as storage  # noqa: E402
from engine.build import build  # noqa: E402
from engine.pack import pack  # noqa: E402
from engine.profile import load  # noqa: E402
from test_hbo import obj  # noqa: E402


class NativeOutputTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.source = self.base / "original.spp"
        self.payloads = {"a/b": b"nested", "a_b": b"flat", "manifest.json": b"native manifest",
                         "../outside.bin": b"native parent identifier"}
        with h5py.File(self.source, "w") as native:
            for name, raw in self.payloads.items():
                native.create_dataset(name, data=np.frombuffer(raw, dtype="u1"))
        self.original = self.source.read_bytes()

    def test_pack_rejects_source_aliases(self):
        alias = self.base / "hard-link.spp"
        os.link(self.source, alias)
        for output in (self.source, alias):
            with self.subTest(output=output):
                with self.assertRaisesRegex(ValueError, "source"):
                    pack(self.source, output)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_pack_failure_preserves_prior_archive_and_cleans_private_file(self):
        target = self.base / "previous.uspp"
        target.write_bytes(b"previous successful output")
        with mock.patch("engine.pack.add_captures", side_effect=OSError("disk full")), self.assertRaisesRegex(OSError, "disk full"):
            pack(self.source, target)
        self.assertEqual(target.read_bytes(), b"previous successful output")
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertEqual(list(self.base.glob(".uspp-*")), [])

    def test_native_payloads_are_read_in_order_and_in_small_parts(self):
        expected = {}
        with h5py.File(self.source, "r+") as native:
            for name, shape, chunks in (("grid", (3, 97, 4097), (1, 13, 127)), ("wide", (2, 524300), None)):
                array = np.arange(np.prod(shape), dtype="u4").reshape(shape).astype(">u2")
                native.create_dataset(name, data=array, chunks=chunks)
                expected[name] = array.tobytes()
            native.create_dataset("scalar_be", data=np.array(0x12345678, dtype=">u4"))
            expected["scalar_be"] = b"\x12\x34\x56\x78"
        read, lengths = h5py.Dataset.read_direct, []

        def bounded_read(dataset, values, *selection):
            lengths.append(values.nbytes)
            self.assertLessEqual(values.nbytes, 1024**2)
            return read(dataset, values, *selection)
        archive = self.base / "streamed.uspp"
        with mock.patch.object(h5py.Dataset, "read_direct", bounded_read):
            pack(self.source, archive)
        self.assertGreater(len(lengths), 10)
        with zipfile.ZipFile(archive) as packed:
            references = json.loads(packed.read("datasets.json"))
            for path, data in expected.items():
                self.assertEqual(packed.read(references[path]["data_file"]), data)

    def test_late_stream_read_failure_keeps_prior_archive_and_closes_source(self):
        with h5py.File(self.source, "r+") as native:
            native.create_dataset("z-payload", shape=(3 * 1024**2,), dtype="u1")
        original = self.source.read_bytes()
        output = self.base / "previous.uspp"
        output.write_bytes(b"previous complete archive")
        read = h5py.Dataset.read_direct

        def fail_later(dataset, values, part):
            if dataset.name == "/z-payload" and part[0].start >= 1024**2:
                raise OSError("late native read failure")
            return read(dataset, values, part)
        with mock.patch.object(h5py.Dataset, "read_direct", fail_later):
            with self.assertRaisesRegex(ValueError, "late native read failure"):
                pack(self.source, output)
        with h5py.File(self.source, "r+"):
            pass  # The failed extraction no longer owns the source handle.
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(output.read_bytes(), b"previous complete archive")
        self.assertEqual(list(self.base.glob(".uspp-*")), [])

    def test_native_rebuild_streams_payloads_and_retains_creation_properties(self):
        with h5py.File(self.source, 'r+') as native:
            native.create_dataset('contiguous', data=np.arange(3 * 1024**2 + 7, dtype='u1'))
            grid = np.arange(3 * 71 * 4201, dtype='u4').reshape(3, 71, 4201).astype('>u2')
            native.create_dataset('filtered', data=grid, chunks=(1, 17, 211), maxshape=(None, 71, 4201),
                                  compression='gzip', compression_opts=7, shuffle=True, fletcher32=True,
                                  fillvalue=3, track_order=True, track_times=True)
            native.create_dataset('lzf', data=np.arange(27 * 41, dtype='i4').reshape(27, 41),
                                  compression='lzf', chunks=(7, 11))
            native.create_dataset('empty_filtered', shape=(0, 4), dtype='u2', chunks=(8, 4),
                                  maxshape=(None, 4), compression='gzip', fillvalue=2)
            native.create_dataset('nan_scalar', data=np.array([0x7FA12345], dtype='>u4').view('>f4').reshape(()))
            dcpl = h5py.h5p.create(h5py.h5p.DATASET_CREATE)
            dcpl.set_layout(h5py.h5d.COMPACT)
            compact = h5py.h5d.create(native.id, b'compact_be', h5py.h5t.STD_U8BE,
                                     h5py.h5s.create_simple((3,)), dcpl=dcpl)
            compact.write(h5py.h5s.ALL, h5py.h5s.ALL, np.array([1, 2, 3], dtype='u1'))
        before = self.source.read_bytes()
        archive, output = self.base / 'stream-build.uspp', self.base / 'stream-build.spp'
        pack(self.source, archive)
        read, streamed_sizes = zipfile.ZipExtFile.read, []
        def bounded_read(member, n=-1):
            if member.name.startswith('data/'):
                self.assertGreaterEqual(n, 0, 'unbounded native payload read')
                self.assertLessEqual(n, 1024**2)
                streamed_sizes.append(n)
            return read(member, n)
        with mock.patch.object(zipfile.ZipExtFile, 'read', bounded_read):
            build(archive, output)
        self.assertGreater(len(streamed_sizes), 10)
        with h5py.File(self.source) as original, h5py.File(output) as restored:
            for path in ('contiguous', 'filtered', 'lzf', 'empty_filtered', 'nan_scalar', 'compact_be'):
                with self.subTest(path=path):
                    expected, actual = original[path], restored[path]
                    self.assertEqual(actual.shape, expected.shape)
                    self.assertTrue(expected.id.get_type().equal(actual.id.get_type()))
                    self.assertTrue(expected.id.get_create_plist().equal(actual.id.get_create_plist()))
                    self.assertEqual(b''.join(storage.read_blocks(expected)), b''.join(storage.read_blocks(actual)))
            scalar = np.empty((), dtype='>f4')
            restored['nan_scalar'].read_direct(scalar)
            self.assertEqual(scalar.tobytes(), b'\x7f\xa1\x23\x45')
        self.assertEqual(self.source.read_bytes(), before)

        prior = b'previous native output'
        output.write_bytes(prior)
        seen = 0
        def fail_late(member, n=-1):
            nonlocal seen
            if member.name.startswith('data/'):
                seen += n
                if seen > 2 * 1024**2:
                    raise OSError('late ZIP payload failure')
            return read(member, n)
        with mock.patch.object(zipfile.ZipExtFile, 'read', fail_late), self.assertRaisesRegex(OSError, 'late ZIP payload failure'):
            build(archive, output)
        self.assertEqual(output.read_bytes(), prior)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(list(self.base.glob('.uspp-*')), [])

    def test_ordinary_pack_rebuild_preserves_scalar_types_shapes_and_cache(self):
        with h5py.File(self.source, "r+") as native:
            native.attrs["small_scalar"] = np.uint16(7)
            native["a"].attrs["small_array"] = np.array([1, 2], dtype="uint64")
            scalar = native.create_dataset("scalar", data=np.float32(1.25))
            scalar.attrs["signed"] = np.int16(-2)
            native.create_dataset("matrix", data=np.arange(6, dtype=">u2").reshape(2, 3))
            native.create_dataset("empty", shape=(0, 2), dtype="u2")
            native.create_dataset("texture-cache/data", data=np.array([1, 2], dtype="u1"))
            for obj in (native, native["a"], scalar):
                attribute = h5py.h5a.create(obj.id, b"big_endian_byte", h5py.h5t.STD_U8BE,
                                           h5py.h5s.create(h5py.h5s.SCALAR))
                attribute.write(np.array(7, dtype="u1"))
        before = self.source.read_bytes()
        archive, rebuilt = self.base / "typed.uspp", self.base / "typed.spp"
        pack(self.source, archive)
        build(archive, rebuilt)
        with h5py.File(self.source) as original, h5py.File(rebuilt) as restored:
            paths = ["/"]
            original.visit(paths.append)
            rebuilt_paths = ["/"]
            restored.visit(rebuilt_paths.append)
            self.assertEqual(paths, rebuilt_paths)
            for path in paths:
                expected, actual = original[path], restored[path]
                if isinstance(expected, h5py.Dataset):
                    self.assertEqual(expected.shape, actual.shape)
                    self.assertTrue(expected.id.get_type().equal(actual.id.get_type()))
                    np.testing.assert_equal(expected[()], actual[()])
                self.assertEqual(set(expected.attrs), set(actual.attrs))
                for key in expected.attrs:
                    self.assertEqual(expected.attrs.get_id(key).shape, actual.attrs.get_id(key).shape)
                    self.assertTrue(expected.attrs.get_id(key).get_type().equal(actual.attrs.get_id(key).get_type()))
                    np.testing.assert_equal(expected.attrs[key], actual.attrs[key])
        self.assertEqual(self.source.read_bytes(), before)

    def test_failed_native_read_stops_ordinary_pack_without_replacing_output(self):
        archive = self.base / "previous.uspp"
        archive.write_bytes(b"previous complete archive")
        read = h5py.Dataset.read_direct

        def fail_read(dataset, values, part):
            if dataset.name == "/a/b":
                raise OSError("unreadable fixture payload")
            return read(dataset, values, part)
        with mock.patch.object(h5py.Dataset, "read_direct", fail_read):
            with self.assertRaisesRegex(ValueError, "Failed to read native dataset a/b"):
                pack(self.source, archive)
        self.assertEqual(archive.read_bytes(), b"previous complete archive")
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_unsupported_native_links_stop_before_dereference_or_publication(self):
        for kind in ("alias", "cycle", "soft", "external"):
            with self.subTest(kind=kind):
                source = self.base / f"{kind}.spp"
                with h5py.File(source, "w") as native:
                    native.create_dataset("original", data=np.uint8(3))
                    if kind == "alias":
                        native["second"] = native["original"]
                    elif kind == "cycle":
                        native["cycle"] = native["/"]
                    elif kind == "soft":
                        native["projectsettings.ini"] = h5py.SoftLink("/original")
                    else:
                        native["projectsettings.ini"] = h5py.ExternalLink("missing.spp", "/original")
                before = source.read_bytes()
                archive = self.base / "previous.uspp"
                archive.write_bytes(b"previous")
                with self.assertRaisesRegex(ValueError, "native link"):
                    pack(source, archive)
                self.assertEqual(archive.read_bytes(), b"previous")
                self.assertEqual(source.read_bytes(), before)

    def test_invalid_rebuild_metadata_or_missing_payload_preserves_prior_output(self):
        packed, broken, target = (self.base / name for name in ("packed.uspp", "broken.uspp", "previous.spp"))
        pack(self.source, packed)
        for defect in ("dtype", "shape", "attribute", "payload", "decoded-only"):
            with self.subTest(defect=defect), zipfile.ZipFile(packed) as source, zipfile.ZipFile(broken, "w") as output:
                tree = json.loads(source.read("structure.json"))
                datasets = json.loads(source.read("datasets.json"))
                if defect == "dtype":
                    tree["children"]["a_b"]["dtype"] = "invalid-dtype"
                elif defect == "shape":
                    datasets["a_b"]["creation_props"]["shape"] = [999]
                elif defect == "attribute":
                    datasets["a_b"].update(attributes={"bad": 1}, attributes_dtypes={"bad": "invalid-dtype"})
                elif defect == "decoded-only":
                    datasets["a_b"].update(is_hbo=True, hbo_header={"format": "v10"},
                                           decoded_file="decoded/guessed.json")
                    output.writestr("decoded/guessed.json", json.dumps({"data": {"Example": {"value": 1}}}))
                for member in source.namelist():
                    if defect in ("payload", "decoded-only") and member == datasets["a_b"]["data_file"]:
                        continue
                    data = json.dumps(tree) if member == "structure.json" else (
                        json.dumps(datasets) if member == "datasets.json" else source.read(member))
                    output.writestr(member, data)
            target.write_bytes(b"previous successful native output")
            with self.assertRaises((ValueError, TypeError, KeyError)):
                build(broken, target)
            self.assertEqual(target.read_bytes(), b"previous successful native output")
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_nonfinite_native_attributes_are_reported_before_pack(self):
        archive = self.base / "previous.uspp"
        archive.write_bytes(b"previous")
        for value in (np.nan, np.inf, -np.inf):
            with self.subTest(value=value):
                with h5py.File(self.source, "r+") as native:
                    native["a"].attrs["nonfinite"] = np.float32(value)
                with self.assertRaisesRegex(ValueError, "non-finite native attribute"):
                    pack(self.source, archive)
                self.assertEqual(archive.read_bytes(), b"previous")

    def test_packed_references_distinguish_native_paths_and_rebuild(self):
        archive = self.base / "packed.uspp"
        pack(self.source, archive)
        with zipfile.ZipFile(archive) as packed:
            datasets = json.loads(packed.read("datasets.json"))
            self.assertEqual(len(packed.namelist()), len(set(packed.namelist())))
            self.assertEqual(len({d["data_file"] for d in datasets.values()}), len(self.payloads))
            for path, raw in self.payloads.items():
                self.assertEqual(packed.read(datasets[path]["data_file"]), raw)
        rebuilt = self.base / "rebuilt.spp"
        build(archive, rebuilt)
        with h5py.File(rebuilt) as native:
            for path, raw in self.payloads.items():
                self.assertEqual(bytes(native[path][()]), raw)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_failed_raster_attachment_preserves_the_previous_archive(self):
        capture = self.base / "capture"
        capture.mkdir()
        (capture / "pixels.png").write_bytes(b"required pixels")
        target = self.base / "previous.uspp"
        target.write_bytes(b"previous complete archive")
        cases = [
            (dict(requests=[dict(id="needed")], assets=[dict(request_id="needed", path="pixels.png")]), 1),
            (dict(requests=[dict(id="needed")], assets=[]), 100),
            (dict(requests=[dict(id="needed")], assets=[dict(request_id="needed", path="missing.png")]), 100),
            (dict(requests=[dict(id="needed")], assets=[dict(request_id="needed", path="pixels.png")],
                  warnings=["failed to capture the other required channel"]), 100),
        ]
        for manifest, budget in cases:
            with self.subTest(manifest=manifest):
                (capture / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                with self.assertRaises((ValueError, FileNotFoundError)):
                    pack(self.source, target, captures=capture, budget=budget)
                self.assertEqual(target.read_bytes(), b"previous complete archive")
                self.assertEqual(self.source.read_bytes(), self.original)
                self.assertEqual(list(self.base.glob(".uspp-*")), [])
        (capture / "manifest.json").write_text(json.dumps(cases[0][0]), encoding="utf-8")
        result = subprocess.run([sys.executable, str(ROOT / "spp_downgrader/uspp_tool.py"), "pack",
            str(self.source), "-o", str(target), "--raster-capture-dir", str(capture), "--raster-budget-mb", "0"],
            capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Raster budget exceeded", result.stderr)
        self.assertNotIn("packed ->", result.stdout)
        self.assertEqual(target.read_bytes(), b"previous complete archive")
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_rebuild_failure_preserves_existing_destination_and_input(self):
        archive = self.base / "packed.uspp"
        pack(self.source, archive)
        before = archive.read_bytes()
        rebuilt = self.base / "previous.spp"
        rebuilt.write_bytes(self.original)
        with mock.patch.object(storage, "create_dataset", side_effect=OSError("write failed")), \
                self.assertRaisesRegex(OSError, "write failed"):
            build(archive, rebuilt)
        self.assertEqual(rebuilt.read_bytes(), self.original)
        self.assertEqual(archive.read_bytes(), before)
        with self.assertRaisesRegex(ValueError, "source"):
            build(archive, archive)
        self.assertEqual(archive.read_bytes(), before)
        self.assertEqual(list(self.base.glob(".uspp-*")), [])

    def test_a_failed_conversion_keeps_the_previous_project_and_the_archive(self):
        for data in (hbo.write(obj("Root", uid=1), True, 91)[:-1], hbo.write(obj("DataActionSmudge", uid=1), True, 91)):
            with h5py.File(self.source, "a") as native:
                if "custom.bin" in native:
                    del native["custom.bin"]
                native.create_dataset("custom.bin", data=np.frombuffer(data, dtype="u1"))
            archive, target = self.base / "chain.uspp", self.base / "previous.spp"
            pack(self.source, archive)
            before = archive.read_bytes()
            target.write_bytes(b"previous native output")
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "HBO migration failed for custom.bin"):
                build(archive, target, profile=load("12.1", "9"), target="9")
            self.assertEqual(target.read_bytes(), b"previous native output")
            self.assertEqual(archive.read_bytes(), before)
            self.assertEqual(list(self.base.glob(".uspp-*")), [])

@unittest.skipUnless(os.name == "nt", "build.ps1 stages the Windows converter")
class BuildStagingTests(unittest.TestCase):
    def test_failed_build_copy_or_swap_keeps_the_previous_converter(self):
        quote = lambda value: "'" + str(value).replace("'", "''") + "'"
        for scenario in ("native", "copy", "swap", "rollback", "success"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                base = Path(directory).resolve()
                script = base / "build.ps1"
                script.write_text((ROOT / "build.ps1").read_text(encoding="utf-8"), encoding="utf-8")
                dist = base / "spp_downgrader/dist/uspp_tool/uspp_tool.exe"
                installed = base / "universal_spp_plugin/bin/uspp_tool/uspp_tool.exe"
                legacy = base / "universal_spp_plugin/bin/uspp_tool.exe"
                for path, data in ((dist, b"new"), (installed, b"previous"), (legacy, b"legacy")):
                    self.assertTrue(path.resolve().is_relative_to(base))
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                command = "function global:python { & " + quote(sys.executable) + " -c " + quote(
                    "import sys; sys.exit(7)" if scenario == "native" else "import sys; sys.exit(0)")
                command += "; $global:LASTEXITCODE = $LASTEXITCODE }\n"
                if scenario == "copy":
                    command += r"""
function global:Copy-Item {
    param($LiteralPath, $Destination, [switch]$Recurse)
    Microsoft.PowerShell.Management\Copy-Item -LiteralPath $LiteralPath -Destination $Destination -Recurse:$Recurse
    throw 'injected staging copy failure'
}
"""
                if scenario in ("swap", "rollback"):
                    command += r"""
function global:Rename-Item {
    param($LiteralPath, $NewName)
    if ([IO.Path]::GetFileName($LiteralPath).StartsWith('.uspp-stage-')) { throw 'injected publish failure' }
"""
                    if scenario == "rollback":
                        command += "    if ([IO.Path]::GetFileName($LiteralPath).StartsWith('.uspp-backup-')) { throw 'injected rollback failure' }\n"
                    command += "    Microsoft.PowerShell.Management\\Rename-Item -LiteralPath $LiteralPath -NewName $NewName\n}\n"
                command += "$failed = $false; $message = ''\ntry { & " + quote(script) + " } catch { $failed = $true; $message = $_.Exception.Message }\n"
                expected = "$false" if scenario == "success" else "$true"
                command += f"if ($failed -ne {expected}) {{ throw 'unexpected build result' }}\nWrite-Output $message\nexit 0"
                result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                        capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                bin_dir = installed.parent.parent
                self.assertEqual(list(bin_dir.glob(".uspp-stage-*")), [])
                if scenario == "rollback":
                    backups = list(bin_dir.glob(".uspp-backup-*/uspp_tool.exe"))
                    self.assertEqual(len(backups), 1)
                    self.assertEqual(backups[0].read_bytes(), b"previous")
                    self.assertIn(str(backups[0].parent), result.stdout)
                else:
                    self.assertEqual(installed.read_bytes(), b"new" if scenario == "success" else b"previous")
                    self.assertEqual(list(bin_dir.glob(".uspp-backup-*")), [])
                self.assertEqual(legacy.exists(), scenario != "success")
                if scenario == "native":
                    self.assertIn("PyInstaller failed with exit code 7", result.stdout)
                elif scenario == "copy":
                    self.assertIn("injected staging copy failure", result.stdout)
                elif scenario == "swap":
                    self.assertIn("injected publish failure", result.stdout)


if __name__ == "__main__":
    unittest.main()
