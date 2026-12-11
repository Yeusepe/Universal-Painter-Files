import json
import contextlib
import io
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from unittest import mock

import h5py


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader" / "spp_builder"))

import raster_resources as rr  # noqa: E402
from spp_builder import SPPBuilder, _raster_request_applies_to_target  # noqa: E402


def _chunk(kind, payload):
    import binascii
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", binascii.crc32(body) & 0xFFFFFFFF)


def png_rgba(r, g, b, a=255):
    row = b"\x00" + bytes([r, g, b, a])
    return (
        rr.PNG_SIG
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(row))
        + _chunk(b"IEND", b"")
    )


class SPPBuilderRasterTests(unittest.TestCase):
    def test_incompatible_substance_filter_uses_exact_embedded_resource_identity(self):
        try:
            import py7zr
        except ImportError:
            self.skipTest('optional py7zr is not installed')
        from lib.hbo_reserializer import HBOSerializer, runtime
        bad_token, good_token = 'a' * 40 + '.sbsar', 'b' * 40 + '.sbsar'
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            payloads = []
            for index, fmt in enumerate((9, 6)):
                assembly = base / 'metal.sbsasm'
                assembly.write_bytes(b'SBAM\x00\x00' + bytes([fmt, 0]))
                bundle = base / f'{index}.7z'
                with py7zr.SevenZipFile(bundle, 'w') as packed:
                    packed.write(assembly, arcname='metal.sbsasm')
                payloads.append(bundle.read_bytes())
            archive = base / 'source.uspp'
            with zipfile.ZipFile(archive, 'w') as zf:
                for index, payload in enumerate(payloads):
                    zf.writestr(f'data/{index}.bin', payload)
                for token, payload in zip((bad_token, good_token), payloads):
                    zf.writestr(f'data/resources_{token}.bin', payload)
            inventory = {f'resources/{token}': dict(data_file=f'data/{i}.bin')
                         for i, token in enumerate((bad_token, good_token))}
            saved = runtime.DROP_SUBSTANCE_GRAPHS
            self.addCleanup(setattr, runtime, 'DROP_SUBSTANCE_GRAPHS', saved)
            with zipfile.ZipFile(archive) as zf:
                for datasets in (inventory, dict.fromkeys(inventory, {})):
                    SPPBuilder(target_major=8)._compute_drop_substance_graphs(zf, datasets)
                    self.assertEqual(runtime.DROP_SUBSTANCE_GRAPHS, {bad_token})

            serializer = HBOSerializer(struct.pack('<III', 0x1B7C2FDD, 1, 17))
            for name in ('DataSourceProcedural', 'DataActionFilterProcedural'):
                for url, removed in (
                        (f'/unrelated-display-name?version={bad_token}', True),
                        (f'/metal?version={good_token}', False),
                        (f'/CompatibleMetalPaint?version={good_token}', False),
                        (f'/metal/{bad_token}?version={good_token}', False),
                        ('/metal', False),
                        (f'/metal?version={bad_token}&version={good_token}', False)):
                    with self.subTest(name=name, url=url):
                        root = (name, [('procedural', 18, ('object', ('DataProcedural', [
                            ('urlToSbsRes', 16, ('string', url.encode()))])))])
                        result = serializer._filter_v11_fields(root, set())
                        self.assertEqual(result is None, removed)
                        if not removed:
                            self.assertIs(result, root)
            with zipfile.ZipFile(archive) as zf:
                SPPBuilder(target_major=8, preserve_source=True)._compute_drop_substance_graphs(zf, inventory)
            self.assertEqual(runtime.DROP_SUBSTANCE_GRAPHS, set())

    def test_required_captures_cannot_be_silently_skipped(self):
        cases = [
            [],
            [{"request_id": "needed", "mime": "image/png"}],
            [{"request_id": "needed", "archive_path": "capture.png", "mime": "image/jpeg"}],
            [{"request_id": "other", "archive_path": "capture.png", "mime": "image/png"}],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "capture.uspp"
            for assets in cases:
                with self.subTest(assets=assets):
                    with zipfile.ZipFile(path, "w") as archive:
                        archive.writestr("capture.png", png_rgba(1, 2, 3))
                        archive.writestr("raster/manifest.json", json.dumps({"version": 1, "assets": assets}))
                    builder = SPPBuilder(target_major=10)
                    builder._raster_required_ids = {"needed"}
                    with zipfile.ZipFile(path) as archive, self.assertRaises(ValueError):
                        builder._prepare_raster_resources(archive)
            # One valid resource cannot hide a second missing required request.
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("capture.png", png_rgba(1, 2, 3))
                archive.writestr("raster/manifest.json", json.dumps({"version": 1, "assets": [
                    {"request_id": "needed", "archive_path": "capture.png", "mime": "image/png"}]}))
            builder._raster_required_ids = {"needed", "missing"}
            with zipfile.ZipFile(path) as archive, self.assertRaisesRegex(ValueError, "Not every"):
                builder._prepare_raster_resources(archive)

    def test_missing_encoder_or_writer_is_fatal_only_when_needed(self):
        builder = SPPBuilder(target_major=10)
        with mock.patch.dict(sys.modules, raster_resources=None):
            builder._prepare_raster_resources(None)
            builder._inject_raster_resources(None)
            builder._raster_required_ids = {"needed"}
            with self.assertRaises(ImportError):
                builder._prepare_raster_resources(None)
            builder._prepared_raster_resources = [{"token": "needed"}]
            with self.assertRaises(ImportError):
                builder._inject_raster_resources(None)

    def test_exact_rebuild_skips_unused_captures_and_clears_prior_preparation(self):
        builder = SPPBuilder(preserve_source=True)
        builder._raster_required_ids = {"old-target-request"}
        builder._prepared_raster_resources = [{"token": "previous-build"}]
        builder._raster_replacements = {"old-target-request": [{"url": "/previous"}]}
        with mock.patch.dict(sys.modules, raster_resources=None):
            builder._prepare_raster_resources(None)
            builder._inject_raster_resources(None)
        self.assertEqual(builder._prepared_raster_resources, [])
        self.assertEqual(builder._raster_replacements, {})
        with tempfile.TemporaryDirectory() as td:
            source, output = Path(td) / "input.uspp", Path(td) / "exact.spp"
            with zipfile.ZipFile(source, "w") as archive:
                documents = {
                    "manifest.json": {}, "metadata.json": {}, "groups.json": {},
                    "structure.json": {"children": {"unchanged": {
                        "type": "dataset", "path": "unchanged", "dtype": "uint8", "shape": [3]}}},
                    "datasets.json": {"unchanged": {"data_file": "data/unchanged.bin"}},
                    "raster/manifest.json": {"version": 1, "assets": [{"request_id": "old-target-request",
                        "archive_path": "capture.png", "mime": "image/png"}]},
                }
                for name, value in documents.items():
                    archive.writestr(name, json.dumps(value))
                archive.writestr("data/unchanged.bin", b"raw")
                archive.writestr("capture.png", png_rgba(1, 2, 3))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertTrue(builder.build_from_uspp(source, output))
            with h5py.File(output) as native:
                self.assertEqual(list(native), ["unchanged"])
                self.assertEqual(bytes(native["unchanged"][()]), b"raw")

    def test_required_raster_injection_failure_stops_build_and_keeps_destination(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            source, output = base / "input.uspp", base / "previous.spp"
            output.write_bytes(b"previous native output")
            with zipfile.ZipFile(source, "w") as archive:
                for name, value in (("manifest.json", {}), ("metadata.json", {}),
                                    ("structure.json", {"children": {}}), ("groups.json", {}), ("datasets.json", {})):
                    archive.writestr(name, json.dumps(value))
            builder = SPPBuilder()
            def prepare(_):
                builder._prepared_raster_resources = [{"token": "required"}]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                    mock.patch.object(builder, "_prepare_raster_resources", side_effect=prepare), \
                    mock.patch.object(rr, "write_prepared_resource", side_effect=RuntimeError("injection failed")):
                self.assertFalse(builder.build_from_uspp(source, output))
            self.assertIn("injection failed", builder.errors[-1])
            self.assertEqual(output.read_bytes(), b"previous native output")

    def test_sdk_unused_texture_set_does_not_require_an_image(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "unused.uspp"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("raster/manifest.json", json.dumps({"version": 1,
                    "requests": [{"id": "unused", "target": "10"}], "assets": [],
                    "skipped_requests": [{"request_id": "unused", "reason": "unused_texture_set"}]}))
            builder = SPPBuilder(target_major=10)
            with zipfile.ZipFile(path) as archive:
                builder._report_raster_fallbacks(archive, {})
                builder._prepare_raster_resources(archive)
            self.assertEqual(builder._raster_required_ids, set())
            self.assertEqual(builder._prepared_raster_resources, [])

    def test_modified_small_dataset_clamps_preserved_chunk_to_new_shape(self):
        raw = b"source project settings payload"
        rewritten = b"small result"
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            zip_path = base / "in.uspp"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("data/projectsettings.ini.bin", raw)

            builder = SPPBuilder(target_major=10)
            builder._prog_done = 0
            builder._prog_total = 1
            tree = {
                "path": "projectsettings.ini",
                "dtype": "uint8",
                "shape": [len(raw)],
            }
            info = {
                "projectsettings.ini": {
                    "creation_props": {
                        "shape": [len(raw)],
                        "maxshape": [None],
                        "chunks": [65536],
                    }
                }
            }
            with (
                zipfile.ZipFile(zip_path) as zf,
                h5py.File(base / "out.spp", "w") as hf,
                mock.patch.object(builder, "_strip_projectsettings_fields", return_value=rewritten),
                mock.patch.object(builder, "_patch_projectsettings_ini", return_value=rewritten),
            ):
                builder._create_dataset(hf, "projectsettings.ini", tree, zf, info)
                dataset = hf["projectsettings.ini"]
                self.assertEqual(bytes(dataset[()]), rewritten)
                self.assertEqual(dataset.chunks, (len(rewritten),))

    def test_raw_hbo_bytes_are_not_reconstructed_from_decoded_sidecars(self):
        raw = struct.pack("<III", 0x1B7C2FDD, 0, 70) + b"source-hbo"
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            zip_path = base / "in.uspp"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("data/paint_document.bin.bin", raw)
                zf.writestr("decoded/paint_document.bin.json", "{not valid json")

            tree = {
                "path": "paint/document.bin",
                "dtype": "uint8",
                "shape": [len(raw)],
            }
            info = {"paint/document.bin": {"is_hbo": True}}
            for preserve in (False, True):
                builder = SPPBuilder(preserve_source=preserve)
                builder._prog_done = 0
                builder._prog_total = 1
                with self.subTest(preserve=preserve), zipfile.ZipFile(zip_path) as zf, \
                        h5py.File(base / "out.spp", "w") as hf:
                    with mock.patch("spp_builder.json.loads") as loads:
                        builder._create_dataset(hf, "document.bin", tree, zf, info)
                    loads.assert_not_called()
                    self.assertEqual(bytes(hf["document.bin"][()]), raw)

    def test_distinct_binary_container_reassembly_preserves_encoded_blobs(self):
        from hbo_encoder import encode_v11_binary
        first, second, text = b"\xff\x00object", b"\x01\x02raw", b"\x00\xfftext"
        expected = struct.pack("<II", 0x69000B11, 2) + b"\x00" + first + b"\x00" + second
        expected += b"\x00" + struct.pack("<I", len(text)) + text
        self.assertEqual(encode_v11_binary({"objects": [first, second], "text_entries": [b"", text]}), expected)

    def test_captured_request_applies_to_its_target_and_older_versions(self):
        request = {"target": "12"}

        self.assertTrue(_raster_request_applies_to_target(request, "12"))
        self.assertTrue(_raster_request_applies_to_target(request, "8.3"))
        self.assertFalse(_raster_request_applies_to_target(request, "12.1"))

    def test_lz4_payload_round_trips_without_stored_size_prefix(self):
        raw = (b"\x10\x20\x30\xff" * 4096) + os.urandom(257)
        compressed = rr.compress_lz4(raw)

        self.assertEqual(rr.lz4.block.decompress(compressed, uncompressed_size=len(raw)), raw)
        self.assertLess(len(compressed), len(raw) // 20)

    def test_prepare_raster_resources_filters_to_target_requests(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = Path(td) / "in.uspp"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("raster/assets/one.png", png_rgba(255, 0, 0))
                zf.writestr("raster/assets/two.png", png_rgba(0, 255, 0))
                zf.writestr("raster/manifest.json", json.dumps({
                    "version": 1,
                    "requests": [{"id": "rf_needed"}, {"id": "rf_other"}],
                    "assets": [
                        {"request_id": "rf_needed", "archive_path": "raster/assets/one.png", "mime": "image/png"},
                        {"request_id": "rf_other", "archive_path": "raster/assets/two.png", "mime": "image/png"},
                    ],
                    "warnings": [],
                }))

            builder = SPPBuilder(target_major=8)
            builder._raster_required_ids = {"rf_needed"}
            with zipfile.ZipFile(zip_path) as zf:
                builder._prepare_raster_resources(zf)

            self.assertEqual(len(builder._prepared_raster_resources), 1)
            self.assertEqual(set(builder._raster_replacements), {"rf_needed"})

    def test_shared_png_is_injected_once_and_keeps_uv_tile_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            zip_path = Path(td) / "in.uspp"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("raster/assets/shared.png", png_rgba(255, 0, 0))
                zf.writestr("raster/manifest.json", json.dumps({
                    "version": 1,
                    "requests": [{"id": "rf_a"}, {"id": "rf_b"}],
                    "assets": [
                        {"request_id": "rf_a", "archive_path": "raster/assets/shared.png",
                         "mime": "image/png", "uv_tile": 1001},
                        {"request_id": "rf_b", "archive_path": "raster/assets/shared.png",
                         "mime": "image/png", "uv_tile": 1002},
                    ],
                    "warnings": [],
                }))

            builder = SPPBuilder(target_major=8)
            builder._raster_required_ids = {"rf_a", "rf_b"}
            with zipfile.ZipFile(zip_path) as zf:
                builder._prepare_raster_resources(zf)

            self.assertEqual(len(builder._prepared_raster_resources), 1)
            self.assertEqual(builder._raster_replacements["rf_a"][0]["uv_tile"], 1001)
            self.assertEqual(builder._raster_replacements["rf_b"][0]["uv_tile"], 1002)
            self.assertEqual(
                builder._raster_replacements["rf_a"][0]["url"],
                builder._raster_replacements["rf_b"][0]["url"],
            )


if __name__ == "__main__":
    unittest.main()
