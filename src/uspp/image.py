"""Painter's resource table, tile index and stored image samples."""
from dataclasses import dataclass
import struct
import zlib
from .errors import Limits, fail

TILES = b".S4TID.."
# Qt variant type of every known header field.
_TYPES = dict(width=3, height=3, pitch=4, version=10, format=10, flags=3, dataSizeRaw=5, dataSizeLZ4=5,
              compression=10, colorSpace=2, alphaFormat=2, ICCdataSize=3)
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


def _header(reader):
    values = {}
    for _ in range(min(reader.uint(), len(_TYPES) + 1)):
        name, kind = reader.string(), reader.uint()
        if name in values or _TYPES.get(name) != kind or reader.take(1) != b"\0":
            fail("IMAGE_UNSUPPORTED", "Image header has an unknown or repeated field", offset=reader.position)
        values[name] = reader.string() if kind == 10 else int.from_bytes(reader.take(8 if kind in (4, 5) else 4), "big", signed=True)
    if values.keys() | {"ICCdataSize"} != _TYPES.keys() or (values["version"], values["compression"]) != ("v2", "lz4"):
        fail("IMAGE_UNSUPPORTED", "Image version, compression or fields are unsupported")
    return values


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
