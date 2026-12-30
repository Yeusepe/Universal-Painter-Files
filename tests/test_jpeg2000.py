"""Painter before 9.1 cannot read JPEG 2000, so its images become LZ4 with the same pixels."""
import io
from pathlib import Path
import struct
import sys
import unittest
from unittest import mock

import lz4.block
import numpy as np
from openjpeg.utils import encode_array

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import build, hbo, jpeg2000  # noqa: E402
from engine.bitmap import read_map, write_map  # noqa: E402


def stored(format, image, tiles, **other):
    """An image as Painter 12 stores it: a map, then tiles in any order, each filled up to eight bytes."""
    height, width = image.shape[:2]
    values = dict(ICCdataSize=(3, 0), alphaFormat=(2, 1), colorSpace=(2, 1), compression=(10, "jp2"), dataSizeRaw=(5, image.nbytes),
                  flags=(3, 0), format=(10, format), height=(3, height), pitch=(4, image.nbytes // height),
                  tilesCount=(3, len(tiles)), version=(10, "v2"), width=(3, width))
    data = write_map(**values | other)
    for left, top, right, bottom, channels in tiles:
        part = image[top:bottom, left:right]
        file = encode_array(np.ascontiguousarray(part[..., :channels] if channels else part), codec_format=1)
        data += struct.pack("<4IQ", left, top, right, bottom, len(file)) + file + b"\xaa" * (-len(file) % 8)
    return data


def image(*shape):
    return np.random.default_rng(1).integers(0, 65536, shape, np.uint16)


class Jpeg2000Tests(unittest.TestCase):
    def check(self, data, expected):
        before, (after, packed) = read_map(data)[0], read_map(jpeg2000.convert(data))
        pixels = np.frombuffer(lz4.block.decompress(packed, uncompressed_size=expected.nbytes), np.uint16)
        np.testing.assert_array_equal(pixels.reshape(expected.shape), expected)
        self.assertEqual((after.pop("compression"), after.pop("dataSizeLZ4")), ((10, "lz4"), (5, len(packed))))
        self.assertEqual(before | after, before | {"ICCdataSize": (3, 0)})
        self.assertNotIn("tilesCount", after)

    def test_every_tile_keeps_its_place_and_all_16_bits(self):
        color = image(64, 96, 4)
        color[:, 64:, 3] = 0xFFFF
        # Opaque tiles have no alpha channel, and the last ones are smaller.
        self.check(stored("RGBA16", color, [(64, 0, 96, 64, 3), (0, 0, 64, 64, 4)]), color)
        gray = image(64, 32)
        self.check(stored("LUM16", gray, [(0, 32, 32, 64, 0), (0, 0, 32, 32, 0)]), gray)

    def test_other_resources_stay_the_same(self):
        for data in (b"", b"\0\0\0\x0c", "jp2".encode("utf-16-be") * 20, write_map(compression=(10, "lz4"), jp2=(3, 1)) + b"pixels"):
            self.assertIsNone(jpeg2000.convert(data))

    def test_an_image_that_cannot_be_converted_stays_and_the_rest_goes_on(self):
        gray = image(64, 32)
        whole = stored("LUM16", gray, [(0, 0, 32, 64, 0)])
        cases = [whole[:-200], stored("BGRA8", gray, [(0, 0, 32, 64, 0)]), stored("LUM16", gray, [(0, 0, 32, 32, 0)]),
                 stored("LUM16", gray, [(0, 0, 32, 64, 0)], width=(3, 64))]
        for data in cases:
            conversion = object.__new__(build._Conversion)
            conversion.painter, conversion.inline = (9, 0, 0), True
            conversion.archive = mock.Mock(**{"data.return_value": data, "is_hbo.return_value": False})
            with mock.patch("sys.stdout", io.StringIO()) as output:
                self.assertIsNone(conversion.data("resources/map"))
            self.assertIn("resources/map will be empty", output.getvalue())

    def test_other_resources_are_still_converted(self):
        preset = hbo.write(hbo.Object("DataExportPreset", []), True, 5)
        conversion = object.__new__(build._Conversion)
        conversion.painter, conversion.inline = (8, 1, 0), True
        conversion.profile = conversion.unreadable_graphs = conversion.captures = None
        conversion.archive = mock.Mock(**{"data.return_value": preset, "is_hbo.return_value": True})
        with mock.patch.object(build, "Migration") as migration:
            migration.return_value = mock.Mock(losses=[], **{"write.return_value": b"converted"})
            self.assertEqual(conversion.data("resources/map"), b"converted")

    def test_only_painter_before_9_1_needs_it(self):
        gray = image(32, 32)
        for version, changed in (((8, 1, 0), True), ((9, 0, 1), True), ((9, 1, 0), False), ((12, 0, 0), False)):
            conversion = object.__new__(build._Conversion)
            conversion.painter, conversion.inline = version, True
            conversion.archive = mock.Mock(**{"data.return_value": stored("LUM16", gray, [(0, 0, 32, 32, 0)]), "is_hbo.return_value": False})
            self.assertEqual(conversion.data("resources/map") is not None, changed)


if __name__ == "__main__":
    unittest.main()
