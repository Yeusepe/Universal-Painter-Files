"""PNG images as the image resources of a Painter project."""
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
import zlib

import h5py
import lz4.block
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine.bitmap import IMAGES, TOC, Bitmap, checksum, painter_image, pixels, read_toc, write_toc  # noqa: E402


def png(width, height, color, samples, depth=8):
    """A PNG with these samples, row after row."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    raw = struct.pack(f">{len(samples)}{'BH'[depth == 16]}", *samples)
    row = len(raw) // height
    rows = b"".join(b"\0" + raw[at:at + row] for at in range(0, len(raw), row))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, color, 0, 0, 0)) \
        + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


class BitmapTests(unittest.TestCase):
    def test_pixels_get_painters_order_and_depth(self):
        for image, expected, name in (
                (png(1, 1, 6, [10, 20, 30, 40]), b"\x1e\x14\x0a\x28", "BGRA8"),
                (png(2, 1, 0, [0x1234, 0xABCD], 16), b"\x34\x12\xcd\xab", "LUM16"),
                (png(1, 1, 2, [0x1234, 0x5678, 0x9ABC], 16), b"\x34\x12\x78\x56\xbc\x9a\xff\xff", "RGBA16")):
            with self.subTest(name=name):
                self.assertEqual(pixels(image).tobytes(), expected)
                self.assertIn(name.encode("utf-16-be"), painter_image(image))
        for broken in (b"", b"not a png", png(1, 1, 6, [1, 2, 3, 4])[:-30]):
            with self.assertRaises(ValueError):
                pixels(broken)

    def test_a_palette_keeps_its_transparency(self):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        image = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 3, 0, 0, 0))
                 + chunk(b"PLTE", bytes([10, 20, 30, 40, 50, 60])) + chunk(b"tRNS", bytes([0, 123]))
                 + chunk(b"IDAT", zlib.compress(bytes([0, 0, 1]))) + chunk(b"IEND", b""))
        self.assertEqual(pixels(image).tolist(), [[[30, 20, 10, 0], [60, 50, 40, 123]]])

    def test_the_compressed_pixels_end_the_resource(self):
        samples = [16, 32, 48, 255] * 4096 + list(os.urandom(256))
        image = png(64, len(samples) // 256, 6, samples)
        data, raw = painter_image(image), pixels(image).tobytes()
        packed = lz4.block.compress(raw, mode="high_compression", compression=9, store_size=False)
        self.assertTrue(data.endswith(packed))
        self.assertLess(len(packed), len(raw) // 20)

    def test_a_bitmap_is_stored_and_listed_once(self):
        bitmap = Bitmap(png(1, 1, 6, [255, 0, 0, 255]), "test")
        with h5py.File.in_memory() as file:
            for _ in range(2):
                bitmap.store(file)
            self.assertEqual(read_toc(file[TOC][()].tobytes()), {IMAGES: [bitmap.url]})
            stored = file["resources"][bitmap.token]
            self.assertEqual(stored[()].tobytes(), bitmap.data)
            self.assertEqual(list(stored.attrs["m3_x64_128"]), list(checksum(bitmap.data)))
            self.assertIn(bitmap.token, file["resources/.alg_meta"])

    def test_the_list_of_resources_keeps_its_storage_and_attributes(self):
        original = {IMAGES: ["/old?version=old.image"], "Other": ["/retained"]}
        self.assertEqual(read_toc(write_toc(original)), original)
        raw = np.frombuffer(write_toc(original), "u1")
        chunked = dict(chunks=(16,), compression="gzip", compression_opts=3, shuffle=True, fletcher32=True)
        for options in ({}, chunked, chunked | {"maxshape": (None,)}):
            with self.subTest(options=options), tempfile.TemporaryDirectory() as folder, \
                    h5py.File(Path(folder, "project.spp"), "w") as file:
                table = file.create_dataset(TOC, data=raw, track_times=True, **options)  # HDF5 reports it so on reading.
                properties = table.id.get_create_plist()
                table.attrs["kept"] = np.array([1, 2], ">u2")
                table.attrs["m3_x64_128"] = np.array([0, 0], ">u8")
                types = {key: table.attrs.get_id(key).get_type() for key in table.attrs}
                bitmap = Bitmap(png(1, 1, 6, [1, 2, 3, 255]), "new")
                bitmap.store(file)
                table = file[TOC]
                self.assertTrue(properties.equal(table.id.get_create_plist()))
                self.assertEqual(table.maxshape, options.get("maxshape", table.shape))
                self.assertTrue(all(kind.equal(table.attrs.get_id(key).get_type()) for key, kind in types.items()))
                self.assertEqual(list(table.attrs["kept"]), [1, 2])
                self.assertEqual(list(table.attrs["m3_x64_128"]), list(checksum(table[()].tobytes())))
                self.assertEqual(read_toc(table[()].tobytes()), original | {IMAGES: original[IMAGES] + [bitmap.url]})


if __name__ == "__main__":
    unittest.main()
