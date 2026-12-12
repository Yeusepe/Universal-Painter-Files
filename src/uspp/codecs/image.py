"""Painter's resource table, tile index and stored image samples."""
from dataclasses import dataclass
import struct
import zlib
from ..errors import Budget, fail

TILE_INDEX_MAGIC = b".S4TID.."
# Qt variant type of every known header field.
_TYPES = dict(width=3, height=3, pitch=4, version=10, format=10, flags=3, dataSizeRaw=5, dataSizeLZ4=5,
              compression=10, colorSpace=2, alphaFormat=2, ICCdataSize=3)
# format: bit depth, components, header flags, alpha formats, storable as PNG
_LAYOUTS = {"BGRA8": (8, 4, 0, (1, 2), True), "RGBA16": (16, 4, 0, (1,), True), "LUM8": (8, 1, 0, (1,), True),
            "LUM16": (16, 1, 2, (2,), True), "RGBA16F": (16, 4, 0, (1,), False), "RGBA32F": (32, 4, 0, (1,), False)}


class _BigEndian:
    def __init__(self, raw, budget):
        self.raw, self.budget, self.position = raw, budget, 0

    def take(self, size):
        self.budget.check()
        if not 0 <= size <= len(self.raw) - self.position:
            fail("RESOURCE_TRUNCATED", "Resource value extends beyond its source", offset=self.position)
        self.position += size
        return self.raw[self.position - size:self.position]

    def uint(self):
        return int.from_bytes(self.take(4), "big")

    def string(self):
        size, offset = self.uint(), self.position
        try:
            return self.take(size).decode("utf-16-be", "surrogatepass")
        except UnicodeError:
            fail("RESOURCE_STRING", "Resource string is not UTF-16", category="unsupported", offset=offset)


def parse_toc(raw, *, limits=None, cancel=None):
    """Return the resources.toc entries as ordered (resource type, URL) pairs."""
    if not raw:
        return []
    reader, result = _BigEndian(raw, Budget(limits, cancel)), []
    for _ in range(reader.uint()):
        kind = reader.string()
        result.extend((kind, reader.string()) for _ in range(reader.uint()))
    if reader.position != len(raw):
        fail("RESOURCE_TOC_TRAILING", "Resource table has an unsupported layout", category="unsupported", offset=reader.position)
    return result


def parse_tile_index(raw, *, limits=None, cancel=None):
    """Return the two header words and ((x, y), identifier bytes) entries of a tile index."""
    reader, entries = _BigEndian(raw, Budget(limits, cancel)), []
    if reader.take(8) != TILE_INDEX_MAGIC:
        fail("TILE_INDEX_INVALID", "Not an image tile index", category="unsupported", offset=0)
    header = reader.uint(), reader.uint()
    for _ in range(reader.uint()):
        position = reader.uint(), reader.uint()
        entries.append((position, reader.take(reader.uint())))
    if reader.position != len(raw):
        fail("TILE_INDEX_INVALID", "Image tile index has trailing data", category="unsupported", offset=reader.position)
    return header, entries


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

    def to_png(self, *, alpha_mode=None):
        """Encode the samples losslessly. Non-opaque images need alpha_mode="straight"."""
        if alpha_mode not in (None, "opaque", "straight"):
            raise ValueError("alpha_mode must be opaque, straight or None")
        if not self.png_compatible:
            fail("IMAGE_PNG_UNSUPPORTED", "PNG cannot represent these samples; export pixels instead", category="unsupported")
        if not self.opaque and alpha_mode != "straight":
            fail("IMAGE_ALPHA_UNKNOWN", "Image has transparent samples; confirm alpha_mode='straight'", category="unsupported")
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
            fail("IMAGE_UNSUPPORTED", "Image header has an unknown or repeated field", category="unsupported", offset=reader.position)
        values[name] = reader.string() if kind == 10 else int.from_bytes(reader.take(8 if kind in (4, 5) else 4), "big", signed=True)
    if values.keys() | {"ICCdataSize"} != _TYPES.keys() or (values["version"], values["compression"]) != ("v2", "lz4"):
        fail("IMAGE_UNSUPPORTED", "Image version, compression or fields are unsupported", category="unsupported")
    return values


def decode_image(raw, *, limits=None, cancel=None):
    """Decode one Alg::ResourceImage v2 payload."""
    try:
        import lz4.block
    except ImportError:
        fail("IMAGE_CODEC_REQUIRED", "Install universal-spp-sdk[images] to decode images", category="missing_resource")
    budget = Budget(limits, cancel)
    reader = _BigEndian(raw, budget)
    values = _header(reader)
    layout = _LAYOUTS.get(values["format"])
    if layout is None:
        fail("IMAGE_UNSUPPORTED", "Image pixel format is unsupported", category="unsupported")
    depth, components, flags, alphas, png = layout
    if values["format"] == "LUM16" and values["flags"] == 0:
        png = False  # The byte order of this variant is not established.
    elif values["flags"] != flags or values["alphaFormat"] not in alphas:
        fail("IMAGE_UNSUPPORTED", "Image flags or alpha format are unsupported", category="unsupported")
    width, height, icc = values["width"], values["height"], values.get("ICCdataSize", 0)
    if width <= 0 or height <= 0:
        fail("IMAGE_SIZE", "Image dimensions are invalid")
    if width * height > budget.limits.max_pixels:
        fail("IMAGE_PIXEL_LIMIT", "Image dimensions exceed the limit", category="policy")
    stride = width * components * (depth // 8)
    end = reader.position + values["dataSizeLZ4"]
    if (values["pitch"], values["dataSizeRaw"]) != (stride, stride * height) or icc < 0 or end + icc != len(raw) or end <= reader.position:
        fail("IMAGE_SIZE", "Image sizes disagree with its pixel layout")
    try:
        pixels = lz4.block.decompress(memoryview(raw)[reader.position:end], uncompressed_size=stride * height)
    except (lz4.block.LZ4BlockError, ValueError, OverflowError):
        fail("IMAGE_CORRUPT", "Image data cannot be decompressed")
    if len(pixels) != stride * height:
        fail("IMAGE_SIZE", "Decompressed image size differs from its pixel layout")
    budget.check()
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
