"""Takes Painter's images apart into pixels, which are far smaller as JPEG XL, and puts them together again byte for byte."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import itertools
import os
import re
import struct

# Not from the package itself, which hides that a part is missing until it is used.
from imagecodecs._jpeg2k import jpeg2k_decode, jpeg2k_encode
from imagecodecs._jpegxl import jpegxl_decode, jpegxl_encode
import lz4.block
import numpy as np

from .bitmap import compress, read_map, write_map

# Bytes per sample, and how many channels are compressed together. That helps colors, but not directions or positions.
FORMATS = {"BGRA8": (1, (3, 1)), "LUM8": (1, (1,)), "RGBA16": (2, (1, 1, 1, 1)), "LUM16": (2, (1,)),
           "RGBA16F": (2, (3, 1)), "RGBA32F": (2, (1,) * 8)}  # The last has 4 channels of two halves each.
TILE = struct.Struct("<4IQ")  # Left, top, right, bottom, and the size of the JPEG 2000 file that follows.
CODESTREAM, CHANNELS = b"jp2c", slice(56, 58)  # Where the pixels of such a file start, and its number of channels.
COMMENT = b"\xff\x64\x00\x25\x00\x01Created by OpenJPEG version 2.4.0"  # A JPEG 2000 marker, its size and text.
THREE_CHANNELS = re.compile(rb"ihdr.{8}\x00\x03", re.DOTALL)  # Newer libraries pack tiles without transparency differently.
LEVELS = None, 4, 9  # LZ4 as Painter writes it, and as this converter does.
LIMIT = 2 ** 28  # Larger images would need several GB of memory.
WORKERS = min(4, os.cpu_count() or 1)  # Each can need 400 MB.
TILES = ThreadPoolExecutor()  # For the tiles of all images, which are small.


class Ahead:
    """Does slow work on many names in threads, a few names ahead of the one that is asked for."""

    def __init__(self, work, names):
        self.work, self.names, self.started = work, list(names), {}
        self.pool = ThreadPoolExecutor(WORKERS)

    def __contains__(self, name):
        return name in self.names

    def __getitem__(self, name):
        at = self.names.index(name)
        for ahead in self.names[at:at + WORKERS + 1]:
            if ahead not in self.started:
                self.started[ahead] = self.pool.submit(self.work, ahead)
        return self.started.pop(name).result()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown(cancel_futures=True)


def is_jpeg2000(data):
    return "jp2".encode("utf-16-be") in data[:1024]


def split(data):
    """An image's data without its pixels, and its pixels. None when it is no image."""
    try:
        header, rest = read_map(data)
    except (ValueError, struct.error):
        return None
    kind = header.get("compression", (0, None))[1]
    if kind not in ("lz4", "jp2"):
        return None
    format, width, height, size = (header[name][1] for name in ("format", "width", "height", "dataSizeRaw"))
    depth, groups = FORMATS.get(format, (0, ()))
    shape = height, width, sum(groups)
    if min(shape) <= 0 or size != height * width * sum(groups) * depth or kind == "jp2" and depth != 2:
        raise ValueError(f"{format} images of this size are not supported")
    head = data[:len(data) - len(rest)]
    if kind == "lz4":
        end = header["dataSizeLZ4"][1]
        pixels = lz4.block.decompress(rest[:end], uncompressed_size=size)
        return head + rest[end:], np.frombuffer(pixels, f"<u{depth}").reshape(shape)
    shell, boxes, files, at = [head], [], [], 0
    for _ in range(header["tilesCount"][1]):
        *box, size = TILE.unpack_from(rest, at)
        start = at + TILE.size
        boxes.append(box)
        files.append(rest[start:start + size])
        shell.append(rest[at:rest.index(CODESTREAM, start) + len(CODESTREAM)])
        at = start + -(-size // 8) * 8
    pixels, drawn = np.full(shape, 0xFFFF, "<u2"), 0
    for (left, top, right, bottom), tile in zip(boxes, TILES.map(jpeg2k_decode, files)):
        tile = tile.reshape(*tile.shape[:2], -1)  # A tile without transparency has no alpha channel.
        if tile.dtype != np.uint16 or tile.shape[:2] != (bottom - top, right - left):
            raise ValueError("a tile has another size or depth than the image says")
        pixels[top:bottom, left:right, :tile.shape[2]] = tile
        drawn += tile.shape[0] * tile.shape[1]
    if drawn != width * height:
        raise ValueError("its tiles do not cover it")
    return b"".join(shell) + rest[at:], pixels


def join(shell, pixels, level=None):
    """The pieces of the data that split() took apart."""
    header, rest = read_map(shell)
    yield shell[:len(shell) - len(rest)]
    if header["compression"][1] == "lz4":
        yield lz4.block.compress(pixels.tobytes(), store_size=False) if level is None else compress(pixels, level)
        yield rest
        return
    starts, at = [], 0
    for _ in range(header["tilesCount"][1]):
        end = rest.index(CODESTREAM, at + TILE.size) + len(CODESTREAM)
        starts.append(rest[at:end])
        at = end
    yield from TILES.map(lambda start: _tile(start, pixels), starts)
    yield rest[at:]


def _tile(start, pixels):
    left, top, right, bottom, _ = TILE.unpack_from(start)
    channels = int.from_bytes(start[TILE.size:][CHANNELS], "big")
    tile = np.ascontiguousarray(pixels[top:bottom, left:right, :channels])
    file = jpeg2k_encode(tile[..., 0] if channels == 1 else tile, level=0, codecformat="j2k", reversible=True, mct=False)
    comment = file.index(COMMENT[:2])  # Ours names another version of the library, or none.
    after = comment + 2 + int.from_bytes(file[comment + 2:comment + 4], "big")
    file = start + file[:comment] + COMMENT + file[after:]
    return file + bytes(-(len(file) - TILE.size) % 8)


def plain(shell, pixels):
    """The image as LZ4, which every version reads. Painter 9.0 and older show JPEG 2000 as empty."""
    header, _ = read_map(shell)
    header.pop("tilesCount", None)
    packed = compress(pixels, level=4)
    # A color profile would follow the pixels. Painter's own maps have none.
    return write_map(**header | dict(compression=(10, "lz4"), dataSizeLZ4=(5, len(packed)), ICCdataSize=(3, 0))) + packed


def shrink(data):
    """What an archive stores for an image: (shell, LZ4 level, JPEG XL files). None when it would not come back exactly."""
    if THREE_CHANNELS.search(data):
        return None
    shell, pixels = split(data) or (None, None)
    if pixels is None or pixels.nbytes > LIMIT:
        return None
    for level in LEVELS if not is_jpeg2000(shell) else LEVELS[:1]:
        if _same(join(shell, pixels, level), data):
            break
    else:
        return None
    ends = list(itertools.accumulate(FORMATS[read_map(shell)[0]["format"][1]][1]))
    planes = [np.ascontiguousarray(pixels[..., start:end] if end - start > 1 else pixels[..., start])
              for start, end in zip([0, *ends], ends)]
    files = [jpegxl_encode(plane, lossless=True, effort=5, numthreads=4) for plane in planes]
    return (shell, level, files) if np.array_equal(decode(files), pixels) else None


def _same(pieces, data):
    at = 0
    for piece in pieces:
        if data[at:at + len(piece)] != piece:
            return False
        at += len(piece)
    return at == len(data)


def decode(files):
    return np.dstack([jpegxl_decode(file, numthreads=4) for file in files])


def restore(shell, level, files, digest):
    """The data that shrink() was given."""
    pixels = decode(files)
    data = b"".join(join(shell, pixels, level))
    # Another release of the libraries could pack the same pixels differently, and then the sizes in the header are wrong.
    return data if hashlib.sha256(data).hexdigest() == digest else plain(shell, pixels)
