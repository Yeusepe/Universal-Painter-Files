"""Independent Qt image headers and literal-only raw LZ4 blocks; no app output."""
import struct


def literal_block(data):
    output = bytearray([min(len(data), 15) << 4])
    if len(data) >= 15:
        length = len(data) - 15
        while length >= 255:
            output.append(255)
            length -= 255
        output.append(length)
    return bytes(output) + data


def native_image_blob(layout, pixels, *, width=2, height=1, changes=None, rename=None,
                      variants=None, nulls=(), compressed=None, reverse=False, icc_profile=b''):
    depth, components, flags, alpha = {"BGRA8": (8, 4, 0, 2), "RGBA16": (16, 4, 0, 1), "LUM16": (16, 1, 2, 2),
        "LUM8": (8, 1, 0, 1), "RGBA16F": (16, 4, 0, 1), "RGBA32F": (32, 4, 0, 1)}[layout]
    compressed = literal_block(pixels) if compressed is None else compressed
    values = dict(width=width, version="v2", pitch=width * components * (depth // 8), height=height,
                  format=layout, flags=flags, dataSizeRaw=len(pixels), dataSizeLZ4=len(compressed),
                  compression="lz4", colorSpace=0, alphaFormat=alpha)
    if layout in ("BGRA8", "RGBA16F"):
        values["ICCdataSize"] = 0
    if icc_profile:
        values['ICCdataSize'] = len(icc_profile)
    values.update(changes or {})
    types = dict(width=3, version=10, pitch=4, height=3, format=10, flags=3,
                 dataSizeRaw=5, dataSizeLZ4=5, compression=10, colorSpace=2, alphaFormat=2, ICCdataSize=3)
    def string(text):
        data = text.encode("utf-16-be")
        return struct.pack(">I", len(data)) + data
    items = list(values.items())
    if reverse:
        items.reverse()
    output = bytearray(struct.pack(">I", len(items)))
    for key, value in items:
        code = types[key]
        output.extend(string((rename or {}).get(key, key)))
        output.extend(struct.pack(">I", (variants or {}).get(key, code)))
        output.append(1 if key in nulls else 0)
        output.extend(string(value) if code == 10 else struct.pack(">q" if code in (4, 5) else ">i", value))
    return bytes(output) + compressed + icc_profile
