"""Makes images in the forms that Painter stores them in."""
import struct

from imagecodecs import jpeg2k_encode
import lz4.block
import numpy as np

from engine.bitmap import write_map

COMMENT = b"\xff\x64\x00\x25\x00\x01Created by OpenJPEG version 2.4.0"


def header(format, image, **other):
    height, width = image.shape[:2]
    return dict(ICCdataSize=(3, 0), alphaFormat=(2, 1), colorSpace=(2, 1), dataSizeRaw=(5, image.nbytes), flags=(3, 0),
                format=(10, format), height=(3, height), pitch=(4, image.nbytes // height), version=(10, "v2"), width=(3, width)) | other


def tiled(format, image, tiles, **other):
    """An image as Painter 12 stores it: a map, then tiles in any order, each filled up to eight bytes."""
    data = write_map(**header(format, image, compression=(10, "jp2"), tilesCount=(3, len(tiles))) | other)
    for left, top, right, bottom, channels in tiles:
        part = np.ascontiguousarray(image[top:bottom, left:right, :channels] if channels else image[top:bottom, left:right])
        stream = jpeg2k_encode(part, level=0, codecformat="j2k", reversible=True, mct=False)
        at = stream.index(COMMENT[:2])
        stream = stream[:at] + COMMENT + stream[at + 2 + int.from_bytes(stream[at + 2:at + 4], "big"):]
        file = struct.pack(">I4sI", 12, b"jP  ", 0x0D0A870A) + struct.pack(">I4s4sI4s", 20, b"ftyp", b"jp2 ", 0, b"jp2 ") \
            + struct.pack(">I4sI4sIIHBBBB", 45, b"jp2h", 22, b"ihdr", bottom - top, right - left, channels or 1, 15, 7, 0, 0) \
            + struct.pack(">I4sBBBI", 15, b"colr", 1, 0, 0, 16) + struct.pack(">I4s", len(stream) + 8, b"jp2c") + stream
        data += struct.pack("<4IQ", left, top, right, bottom, len(file)) + file + bytes(-len(file) % 8)
    return data


def flat(format, image, packed=None, profile=b""):
    """An image as Painter stores it with LZ4."""
    packed = packed or lz4.block.compress(image.tobytes(), store_size=False)
    return write_map(**header(format, image, compression=(10, "lz4"), dataSizeLZ4=(5, len(packed)),
                              ICCdataSize=(3, len(profile)))) + packed + profile


def noise(*shape, type=np.uint16):
    return np.random.default_rng(1).integers(0, np.iinfo(type).max + 1, shape, type)


def smooth(*shape, type=np.uint16):
    """Something like a real image, which JPEG XL can pack better than LZ4."""
    return (np.add.outer(np.arange(shape[0]) * 7, np.arange(shape[1]) * 3)[..., None] + np.arange(shape[2])).astype(type)
