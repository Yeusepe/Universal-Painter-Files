"""Painter's resource table, tile index and stored image samples."""
from dataclasses import dataclass
import struct
import zlib
from .errors import Limits, USPPError, fail

TILES = b".S4TID.."
# Qt variant type of every known header field.
_TYPES = dict(width=3, height=3, pitch=4, version=10, format=10, flags=3, dataSizeRaw=5, dataSizeLZ4=5,
              compression=10, colorSpace=2, alphaFormat=2, ICCdataSize=3)
# What an archive stores as JPEG XL. format: bytes per sample, and how many channels each file has
_FILES = {"BGRA8": (1, (3, 1)), "LUM8": (1, (1,)), "RGBA16": (2, (1, 1, 1, 1)), "LUM16": (2, (1,)),
          "RGBA16F": (2, (3, 1)), "RGBA32F": (2, (1,) * 8)}
_TILE, _CODESTREAM = struct.Struct("<4IQ"), b"jp2c"
_COMMENT = b"\xff\x64\x00\x25\x00\x01Created by OpenJPEG version 2.4.0"  # As in Painter's tiles.
# format: bit depth, components, header flags, alpha formats, storable as PNG
_LAYOUTS = {"BGRA8": (8, 4, 0, (1, 2), True), "RGBA16": (16, 4, 0, (1,), True), "LUM8": (8, 1, 0, (1,), True),
            "LUM16": (16, 1, 2, (2,), True), "RGBA16F": (16, 4, 0, (1,), False), "RGBA32F": (32, 4, 0, (1,), False)}


class _Reader:
    """Big-endian values in the order Qt writes them."""
    def __init__(self, raw):
        self.raw, self.position = raw, 0

    def take(self, size):
        if not 0 <= size <= len(self.raw) - self.position:
            fail("RESOURCE_INVALID", "Resource data is cut short", offset=self.position)
        self.position += size
        return self.raw[self.position - size:self.position]

    def uint(self):
        return int.from_bytes(self.take(4), "big")

    def string(self):
        return self.take(self.uint()).decode("utf-16-be", "replace")

    def finish(self):
        if self.position != len(self.raw):
            fail("RESOURCE_INVALID", "Resource data has an unknown layout", offset=self.position)


def parse_resources(raw):
    """The (type, URL) pairs of resources.toc."""
    reader, found = _Reader(raw), []
    for _ in range(reader.uint() if raw else 0):
        kind = reader.string()
        found += [(kind, reader.string()) for _ in range(reader.uint())]
    reader.finish()
    return found


def parse_tiles(raw):
    """The ((x, y), file name) pairs of an image stored as tiles."""
    reader = _Reader(raw)
    reader.take(16)
    found = [((reader.uint(), reader.uint()), reader.take(reader.uint()).decode("utf-8", "replace")) for _ in range(reader.uint())]
    reader.finish()
    return found


@dataclass(frozen=True)
class Image:
    """Stored samples: RGBA or luminance, big-endian when 16-bit.

    Layouts PNG cannot represent keep their native byte order. No color, alpha or
    material evaluation takes place.
    """
    width: int
    height: int
    bit_depth: int
    components: int
    format: str
    pixels: bytes
    opaque: bool
    png_compatible: bool
    header: dict
    icc_profile: bytes = b""

    def to_png(self, alpha=None):
        """Encode the samples losslessly. Images with transparency need alpha="straight"."""
        if not self.png_compatible:
            fail("IMAGE_PNG_UNSUPPORTED", "PNG cannot represent these samples; export pixels instead")
        if not self.opaque and alpha != "straight":
            fail("IMAGE_ALPHA_UNKNOWN", "The file does not say how its transparency is stored; pass alpha='straight' to export it as is")
        stride = len(self.pixels) // self.height
        rows = b"".join(b"\0" + self.pixels[i:i + stride] for i in range(0, len(self.pixels), stride))
        header = struct.pack(">2I5B", self.width, self.height, self.bit_depth, 6 if self.components == 4 else 0, 0, 0, 0)

        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b"")


def _header(reader, types=_TYPES):
    values = {}
    for _ in range(min(reader.uint(), len(types) + 1)):
        name, kind = reader.string(), reader.uint()
        if name in values or types.get(name) != kind or reader.take(1) != b"\0":
            fail("IMAGE_UNSUPPORTED", "Image header has an unknown or repeated field", offset=reader.position)
        values[name] = reader.string() if kind == 10 else int.from_bytes(reader.take(8 if kind in (4, 5) else 4), "big", signed=True)
    if types is _TYPES and (values.keys() | {"ICCdataSize"} != _TYPES.keys() or (values["version"], values["compression"]) != ("v2", "lz4")):
        fail("IMAGE_UNSUPPORTED", "Image version, compression or fields are unsupported")
    return values


def restore(shell, level, files, limits=Limits()):
    """The bytes that Painter stored, from an archive that keeps an image's pixels as JPEG XL."""
    try:
        import imagecodecs
        import lz4.block
        import numpy as np
    except ImportError:
        fail("IMAGE_CODEC_REQUIRED", "Install universal-spp-sdk[images] to read this image")
    reader = _Reader(shell)
    values = _header(reader, _TYPES | dict(tilesCount=3))
    width, height, (depth, groups) = values.get("width", 0), values.get("height", 0), _FILES.get(values.get("format"), (0, ()))
    if min(width, height) <= 0 or len(groups) != len(files):
        fail("IMAGE_INVALID", "The stored image does not match its header")
    if width * height * depth * sum(groups) > limits.max_read_bytes:
        fail("LIMIT", "The image is too large to read at once")
    try:  # The arrays keep a wrong file from taking more memory than the header says.
        pixels = np.dstack([imagecodecs.jpegxl_decode(file, out=np.empty(
            (height, width) if count == 1 else (height, width, count), f"u{depth}")) for count, file in zip(groups, files)])
    except (RuntimeError, ValueError) as error:
        raise USPPError("IMAGE_INVALID", "The stored image cannot be decompressed") from error
    head, rest, parts = shell[:reader.position], shell[reader.position:], []
    if values.get("compression") == "lz4":
        mode = {} if level is None else dict(mode="high_compression", compression=level)
        return head + lz4.block.compress(pixels.tobytes(), store_size=False, **mode) + rest
    for _ in range(values.get("tilesCount", 0)):
        end = rest.find(_CODESTREAM, _TILE.size) + len(_CODESTREAM)
        if end < _TILE.size:
            fail("IMAGE_INVALID", "A tile of the stored image is missing")
        left, top, right, bottom, _ = _TILE.unpack_from(rest)
        channels = int.from_bytes(rest[_TILE.size + 56:_TILE.size + 58], "big")
        tile = np.ascontiguousarray(pixels[top:bottom, left:right, 0 if channels == 1 else slice(channels)])
        file = imagecodecs.jpeg2k_encode(tile, level=0, codecformat="j2k", reversible=True, mct=False)
        at = file.index(_COMMENT[:2])
        file = rest[:end] + file[:at] + _COMMENT + file[at + 2 + int.from_bytes(file[at + 2:at + 4], "big"):]
        parts.append(file + bytes(-(len(file) - _TILE.size) % 8))
        rest = rest[end:]
    return head + b"".join(parts) + rest


def decode(raw, limits=Limits()):
    """Decode one stored image (Alg::ResourceImage, version 2)."""
    if raw[:8] == TILES:
        fail("IMAGE_TILED", "This image is stored as tiles; decode those instead")
    try:
        import lz4.block
    except ImportError:
        fail("IMAGE_CODEC_REQUIRED", "Install universal-spp-sdk[images] to decode images")
    reader = _Reader(raw)
    values = _header(reader)
    layout = _LAYOUTS.get(values["format"])
    if layout is None:
        fail("IMAGE_UNSUPPORTED", "Image pixel format is unsupported")
    depth, components, flags, alphas, png = layout
    if values["format"] == "LUM16" and values["flags"] == 0:
        png = False  # The byte order of this variant is not established.
    elif values["flags"] != flags or values["alphaFormat"] not in alphas:
        fail("IMAGE_UNSUPPORTED", "Image flags or alpha format are unsupported")
    width, height, icc = values["width"], values["height"], values.get("ICCdataSize", 0)
    if width <= 0 or height <= 0:
        fail("IMAGE_INVALID", "Image dimensions are invalid")
    if width * height > limits.max_pixels:
        fail("LIMIT", "Image dimensions exceed the limit")
    stride = width * components * (depth // 8)
    end = reader.position + values["dataSizeLZ4"]
    if (values["pitch"], values["dataSizeRaw"]) != (stride, stride * height) or icc < 0 or end + icc != len(raw) or end <= reader.position:
        fail("IMAGE_INVALID", "Image sizes disagree with its pixel layout")
    try:
        pixels = lz4.block.decompress(memoryview(raw)[reader.position:end], uncompressed_size=stride * height)
    except (lz4.block.LZ4BlockError, ValueError, OverflowError):
        fail("IMAGE_INVALID", "Image data cannot be decompressed")
    if len(pixels) != stride * height:
        fail("IMAGE_INVALID", "Decompressed image size differs from its pixel layout")
    opaque = components == 1
    if png and depth == 16:
        swapped = bytearray(pixels)
        swapped[::2], swapped[1::2] = pixels[1::2], pixels[::2]
        pixels = bytes(swapped)
        opaque = opaque or pixels[6::8].count(255) == pixels[7::8].count(255) == width * height
    elif png and components == 4:
        swapped = bytearray(pixels)
        swapped[::4], swapped[2::4] = pixels[2::4], pixels[::4]
        pixels = bytes(swapped)
        opaque = pixels[3::4].count(255) == width * height
    return Image(width, height, depth, components, values["format"], pixels, opaque, png, values, raw[end:])
