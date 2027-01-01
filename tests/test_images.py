"""Archives keep the pixels of Painter's images, which must come back byte for byte, and as LZ4 for Painter before 9.1."""
import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

import h5py
import lz4.block
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "spp_downgrader"), str(ROOT / "src")]
from engine import archive, batch, build, hbo, images, pack, profile, settings  # noqa: E402
from engine.bitmap import compress, read_map, write_map  # noqa: E402
from painter_images import flat, noise, smooth, tiled  # noqa: E402
from test_project_versions import settings_bytes  # noqa: E402
import uspp  # noqa: E402
import uspp_tool  # noqa: E402

NAME = "resources/map.image"


class ImageTests(unittest.TestCase):
    def check(self, data, expected):
        before, (after, packed) = read_map(data)[0], read_map(images.plain(*images.split(data)))
        pixels = np.frombuffer(lz4.block.decompress(packed, uncompressed_size=expected.nbytes), np.uint16)
        np.testing.assert_array_equal(pixels.reshape(expected.shape), expected)
        self.assertEqual((after.pop("compression"), after.pop("dataSizeLZ4")), ((10, "lz4"), (5, len(packed))))
        self.assertEqual(before | after, before | {"ICCdataSize": (3, 0)})
        self.assertNotIn("tilesCount", after)

    def test_every_tile_keeps_its_place_and_all_16_bits(self):
        color = noise(64, 96, 4)
        color[:, 64:, 3] = 0xFFFF
        # Opaque tiles have no alpha channel, and the last ones are smaller.
        self.check(tiled("RGBA16", color, [(64, 0, 96, 64, 3), (0, 0, 64, 64, 4)]), color)
        gray = noise(64, 32)
        self.check(tiled("LUM16", gray, [(0, 32, 32, 64, 0), (0, 0, 32, 32, 0)]), gray)

    def test_images_come_back_byte_for_byte(self):
        floats = smooth(40, 30, 4).astype("<f4")
        cases = {
            "tiles in any order": tiled("RGBA16", noise(64, 96, 4), [(64, 0, 96, 64, 4), (0, 0, 64, 64, 4)]),
            "gray tiles": tiled("LUM16", noise(64, 32), [(0, 32, 32, 64, 0), (0, 0, 32, 32, 0)]),
            "16 bit floats": flat("RGBA16F", noise(40, 30, 4)),  # Also those that are not numbers.
            "32 bit floats": flat("RGBA32F", floats),
            "8 bit with a color profile": flat("BGRA8", noise(40, 30, 4, type=np.uint8), profile=b"profile"),
            "8 bit gray": flat("LUM8", noise(40, 30, type=np.uint8)),
            "one pixel": flat("BGRA8", noise(1, 1, 4, type=np.uint8)),
            "one row": flat("LUM16", noise(1, 30)),
            "written by this converter": flat("RGBA16", smooth(40, 30, 4), compress(smooth(40, 30, 4))),
            "written for older versions": flat("RGBA16", smooth(90, 90, 4), compress(smooth(90, 90, 4), 4)),
        }
        for name, data in cases.items():
            with self.subTest(name):
                shell, level, files = images.shrink(data)
                digest = hashlib.sha256(data).hexdigest()
                self.assertEqual(images.restore(shell, level, files, digest), data)
                self.assertEqual(uspp.image.restore(shell, level, files), data)
                self.assertTrue(all(file[:2] == b"\xff\x0a" or file[4:8] == b"JXL " for file in files))

    def test_what_would_not_come_back_exactly_is_left_alone(self):
        color = smooth(64, 64, 4)
        color[..., 3] = 0xFFFF
        good = tiled("LUM16", noise(64, 32), [(0, 0, 32, 64, 0)])
        for data in (b"", b"\0\0\0\x0c", "jp2".encode("utf-16-be") * 20, write_map(compression=(10, "lz4")) + b"pixels",
                     tiled("RGBA16", color, [(0, 0, 64, 64, 3)]), good[:-200], good.replace(b"2.4.0", b"2.3.1"),
                     flat("RGBA16", color, lz4.block.compress(color, store_size=False, mode="fast", acceleration=50)),
                     flat("OTHER", color), flat("RGBA16", color)[:-9]):
            with self.subTest(data[:20]):
                dataset = mock.Mock(nbytes=5000)
                with mock.patch.object(pack.native, "read_blocks", lambda dataset: [data]):
                    self.assertIsNone(pack._shrink(dataset))
        with mock.patch.object(images, "LIMIT", 100):
            self.assertIsNone(images.shrink(good))

    def test_another_library_still_gives_a_valid_image(self):
        pixels = noise(64, 32)
        shell, level, files = images.shrink(tiled("LUM16", pixels, [(0, 0, 32, 64, 0)]))
        again = images.restore(shell, level, files, "another digest")
        np.testing.assert_array_equal(images.split(again)[1][..., 0], pixels)
        self.assertEqual(read_map(again)[0]["compression"], (10, "lz4"))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.project, self.packed = self.base / "project.spp", self.base / "packed.uspp"

    def pack(self, datasets):
        with h5py.File(self.project, "w") as file:
            for name, data in ({settings.DATASET: settings_bytes()} | datasets).items():
                file[name] = np.frombuffer(data, "u1")
                file[name].attrs["m3_x64_128"] = build.checksum(data)
        pack.pack(self.project, self.packed)
        with zipfile.ZipFile(self.packed) as file:
            return json.loads(file.read("datasets.json"))

    def built(self, target=None):
        steps = target and profile.load("12.1", target)
        build.build(self.packed, self.base / "built.spp", profile=steps, target=target)
        with h5py.File(self.base / "built.spp") as file:
            found = {}
            file.visititems(lambda name, item: found.update({name: (item[()].tobytes(), item.attrs["m3_x64_128"].tobytes())})
                            if isinstance(item, h5py.Dataset) else None)
            return found

    def test_projects_and_the_sdk_get_every_byte_back(self):
        many = {f"resources/{index}.image": flat("RGBA16F", smooth(64, 64, 4) + np.uint16(index)) for index in range(12)}
        datasets = many | {NAME: tiled("LUM16", smooth(128, 128, 1)[..., 0], [(0, 0, 128, 128, 0)]),
                           "resources/text": b"text" * 5000, "resources/.alg_meta/map.image": many["resources/0.image"]}
        stored = self.pack(datasets)
        self.assertEqual([name for name, entry in stored.items() if "image" in entry], sorted(many))
        self.assertFalse(any("data_file" in stored[name] for name in many))  # Older converters must not misread them.
        built = self.built()
        for name, data in datasets.items():
            self.assertEqual(built[name], (data, build.checksum(data).tobytes()))
        batch.compare(self.project, self.packed)
        with uspp.Archive(self.packed) as opened:
            self.assertEqual(opened.problems(), [])
            for name, data in datasets.items():
                self.assertEqual(opened.read_dataset(name), data)
                self.assertEqual(opened.dataset_digest(name), hashlib.sha256(data).hexdigest())

    def test_painter_before_9_1_gets_lz4(self):
        pixels = smooth(128, 128, 1)[..., 0] ^ noise(128, 128) % 64
        data = tiled("LUM16", pixels, [(0, 0, 128, 128, 0)])
        for shrunk in (True, False):
            with mock.patch.object(images, "shrink", images.shrink if shrunk else lambda data: None):
                self.assertEqual("image" in self.pack({NAME: data, "resources/text": b"text"})[NAME], shrunk)
            for target in ("9", "8.1"):
                built, sum = self.built(target)[NAME]
                self.assertEqual(sum, build.checksum(built).tobytes())
                np.testing.assert_array_equal(images.split(built)[1][..., 0], pixels)
                self.assertEqual(read_map(built)[0]["compression"], (10, "lz4"))
            self.assertEqual(self.built("10")[NAME][0], data)

    def test_an_image_that_cannot_be_converted_stays_and_the_rest_goes_on(self):
        gray = noise(64, 32)
        whole = tiled("LUM16", gray, [(0, 0, 32, 64, 0)])
        cases = [whole[:-200], tiled("BGRA8", gray, [(0, 0, 32, 64, 0)]), tiled("LUM16", gray, [(0, 0, 32, 32, 0)]),
                 tiled("LUM16", gray, [(0, 0, 32, 64, 0)], width=(3, 64))]
        for data in cases:
            self.pack({NAME: data, "resources/text": b"text"})
            self.assertEqual(self.built("9")[NAME][0], data)
            self.assertIn(f"{NAME} will be empty", self.output.getvalue())
            self.output.truncate(0)

    def test_a_damaged_image_stops_the_build(self):
        self.pack({NAME: tiled("LUM16", smooth(128, 128, 1)[..., 0] ^ noise(128, 128) % 64, [(0, 0, 128, 128, 0)])})
        with zipfile.ZipFile(self.packed) as old, zipfile.ZipFile(self.base / "damaged.uspp", "w") as new:
            for name in old.namelist():
                new.writestr(name, b"damaged" if name.endswith(".0.jxl") else old.read(name))
        for steps, target in ((None, None), (profile.load("12.1", "9"), "9")):
            with self.assertRaises(ValueError):
                build.build(self.base / "damaged.uspp", self.base / "built.spp", profile=steps, target=target)
            self.assertFalse((self.base / "built.spp").exists())
        with uspp.Archive(self.base / "damaged.uspp") as opened, self.assertRaises(uspp.USPPError):
            opened.read_dataset(NAME)

    def test_formats(self):
        """Archives that do not say their format are old, and those from the future are refused."""
        self.pack({"paint/other.bin": b"other"})
        for format, known in ((None, True), (1, True), (2, True), (3, True), (4, False)):
            path = self.base / f"{format}.uspp"
            with zipfile.ZipFile(self.packed) as old, zipfile.ZipFile(path, "w") as new:
                for name in old.namelist():
                    data = old.read(name)
                    if name == "manifest.json":
                        manifest = json.loads(data)
                        self.assertEqual(manifest.pop("format_version"), archive.FORMAT)
                        data = json.dumps(manifest | ({"format_version": format} if format else {}))
                    new.writestr(name, data)
            with archive.Archive(path) as opened:
                self.assertEqual((opened.format, uspp_tool.problem_with(opened)), (format or 1, None if known else uspp_tool.NEWER))
            if known:
                uspp.Archive(path).close()
            else:
                with self.assertRaisesRegex(uspp.USPPError, "newer version"):
                    uspp.Archive(path)


if __name__ == "__main__":
    unittest.main()
