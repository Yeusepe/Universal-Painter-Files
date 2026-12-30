"""Stores images anew that Painter 9.1 and newer keep as JPEG 2000, which older versions show as empty."""
from concurrent.futures import BrokenExecutor, ProcessPoolExecutor
import io
from math import prod
from multiprocessing import parent_process
import os
import struct
from threading import Thread

import numpy as np
from openjpeg import decode

from .bitmap import compress, read_map, write_map

CHANNELS = {"RGBA16": 4, "LUM16": 1}  # Painter only uses JPEG 2000 for these. Its 8 bit and float images stay LZ4.
TILE = struct.Struct("<4IQ")  # Left, top, right, bottom, and the size of the JPEG 2000 file that follows.


WORKERS = min(4, os.cpu_count() or 1)  # Each can need 400 MB.


class Converter:
    """Converts the images of an archive in other processes, because Python waits while the decoder works."""

    def __init__(self, archive):
        self.archive, self.pool, self.started = archive, ProcessPoolExecutor(WORKERS, initializer=_end_with_parent), {}
        self.names = [name for name in archive.datasets if name.startswith("resources/") and "/.alg_meta/" not in name
                      and is_jpeg2000(archive.start(name, 1024))]

    def convert(self, name):
        """The new image, or None when the dataset is no JPEG 2000 image. Also starts on the images that follow."""
        if name not in self.names:
            return None
        at = self.names.index(name)
        try:
            for ahead in self.names[at:at + WORKERS + 1]:
                if ahead not in self.started:
                    self.started[ahead] = self.pool.submit(convert, self.archive.data(ahead))
            return self.started.pop(name).result()
        except BrokenExecutor:  # This computer does not let us start them, or has too little memory.
            return convert(self.archive.data(name))


def _end_with_parent():
    """Otherwise the processes would stay forever when the plugin cancels a conversion."""
    def wait():
        parent_process().join()
        os._exit(1)
    Thread(target=wait, daemon=True).start()


def is_jpeg2000(data):
    return "jp2".encode("utf-16-be") in data[:1024]


def convert(data):
    """The image with the same pixels as LZ4, or None when it is no JPEG 2000 image."""
    if not is_jpeg2000(data):
        return None
    try:
        header, tiles = read_map(data)
    except (ValueError, struct.error):
        return None  # Another kind of resource.
    if header.get("compression") != (10, "jp2"):
        return None
    format, width, height = (header[name][1] for name in ("format", "width", "height"))
    shape = height, width, CHANNELS.get(format, 0)
    size = 2 * prod(shape)
    if not size or size != header["dataSizeRaw"][1]:
        raise ValueError(f"{format} images of this size are not supported")
    image = np.full(shape, 0xFFFF, np.uint16)
    if sum(_draw(image, *tile) for tile in _tiles(tiles, header["tilesCount"][1])) != width * height:
        raise ValueError("its tiles do not cover it")
    del header["tilesCount"]
    packed = compress(image, level=4)
    # A color profile would follow the pixels. Painter's own maps have none.
    return write_map(**header | dict(compression=(10, "lz4"), dataSizeLZ4=(5, len(packed)), ICCdataSize=(3, 0))) + packed


def _tiles(data, count):
    at = 0
    for _ in range(count):
        *box, size = TILE.unpack_from(data, at)
        at += TILE.size
        yield box, data[at:at + size]
        at += -(-size // 8) * 8


def _draw(image, box, file):
    """Decode one tile into the image, and return how many pixels that were."""
    left, top, right, bottom = box
    pixels = decode(io.BytesIO(file))
    pixels = pixels.reshape(*pixels.shape[:2], -1)  # A tile without transparency has no alpha channel.
    if pixels.dtype != np.uint16 or pixels.shape[:2] != (bottom - top, right - left):
        raise ValueError("a tile has another size or depth than the image says")
    image[top:bottom, left:right, :pixels.shape[2]] = pixels
    return (right - left) * (bottom - top)
