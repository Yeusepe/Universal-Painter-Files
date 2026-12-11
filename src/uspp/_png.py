"""Inspect supported PNGs with library chunk checks and bounded pixel decoding."""
from .diagnostics import USPPError, fail


def png_info(raw, *, max_pixels, check=lambda: None):
    check()
    try:
        import png
        import pyspng
    except (ImportError, OSError) as exc:
        raise USPPError("PNG_DEPENDENCY", "Install universal-spp-sdk[images] for PNG inspection and export",
                        category="missing_resource") from exc
    try:
        raw = bytes(raw)
        reader = png.Reader(bytes=raw)
        # Read the first IHDR only: later duplicate headers must not alter the
        # dimensions checked before libspng allocates its output buffer.
        reader.process_chunk()
        if reader.width * reader.height > max_pixels:
            fail("IMAGE_PIXEL_LIMIT", "Evaluated image dimensions exceed policy", category="policy")
        if reader.color_type not in (0, 2, 4, 6) or reader.bitdepth not in (8, 16) or reader.interlace:
            fail("IMAGE_INVALID", "Texture export supports non-interlaced 8/16-bit grayscale, RGB, and alpha PNGs",
                 category="unsupported")
        info = dict(width=reader.width, height=reader.height, bit_depth=reader.bitdepth,
                    components=reader.planes, color_type=reader.color_type, has_alpha=reader.alpha)
        for kind, _ in reader.chunks():
            check()
            if kind in (b"acTL", b"fcTL", b"fdAT", b"tRNS"):
                fail("IMAGE_INVALID", "Texture export requires a static PNG with explicit alpha channels",
                     category="unsupported")
        check()
        # libspng decodes into the buffer sized from that bounded first header.
        # The decoded array is discarded; exporters preserve the original bytes.
        pyspng.c.spng_decode_image_bytes(raw, pyspng.c.SPNG_FMT_RGBA16 if reader.bitdepth == 16 else pyspng.c.SPNG_FMT_RGBA8)
    except (png.Error, EOFError, ValueError, RuntimeError, AttributeError) as exc:
        raise USPPError("IMAGE_INVALID", "Evaluated PNG cannot be decoded", category="unsupported") from exc
    check()
    return info
