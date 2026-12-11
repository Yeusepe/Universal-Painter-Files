"""Observed Alg::ResourceImage v2 layouts as exact canonical image samples."""
import base64
from dataclasses import dataclass, replace
import hashlib
import importlib
import io
import time
from .models import ExportBudget, ExportPolicy, DecodePolicy, freeze, plain
from .diagnostics import fail
from .embedded_resources import EmbeddedResource, _dataset_reference, _ResourceReader


_TYPES = dict(width=3, height=3, pitch=4, version=10, format=10, flags=3,
              dataSizeRaw=5, dataSizeLZ4=5, compression=10, colorSpace=2, alphaFormat=2, ICCdataSize=3)
_LAYOUTS = {"BGRA8": (8, 4, 6, 0, 2), "RGBA16": (16, 4, 6, 0, 1), "LUM16": (16, 1, 0, 2, 2),
            "LUM8": (8, 1, 0, 0, 1), "RGBA16F": (16, 4, None, 0, 1), "RGBA32F": (32, 4, None, 0, 1)}




def _codec():
    try:
        block = importlib.import_module("lz4.block")
    except (ImportError, OSError):
        fail("NATIVE_IMAGE_CODEC_REQUIRED", "Install the SDK images extra to decode native LZ4 image resources", category="missing_resource")
    return block, dict(id="python-lz4.block")


def _header(raw, policy, check):
    position, fields = 0, {}
    def take(size):
        nonlocal position
        check()
        if size > len(raw) - position:
            fail("NATIVE_IMAGE_TRUNCATED", "Native image header exceeds its source", offset=position)
        value = raw[position:position + size]
        position += size
        return value
    def uint():
        return int.from_bytes(take(4), "big")
    def string():
        length = uint()
        if length > policy.max_string_bytes:
            fail("NATIVE_IMAGE_HEADER_LIMIT", "Native image header string exceeds decode policy", category="policy", offset=position - 4)
        if length > 256:
            fail("NATIVE_IMAGE_HEADER_UNSUPPORTED", "Native image header string is outside the declared subset", category="unsupported", offset=position - 4)
        try:
            return take(length).decode("utf-16-be")
        except UnicodeError:
            fail("NATIVE_IMAGE_HEADER_INVALID", "Native image header string is not strict UTF-16BE", offset=position - length)
    count = uint()
    if count not in (11, 12):
        fail("NATIVE_IMAGE_HEADER_UNSUPPORTED", "Native image header field count is outside the observed layouts", category="unsupported", offset=0)
    if count * 2 > policy.max_nodes or count > policy.max_items:
        fail("NATIVE_IMAGE_HEADER_LIMIT", "Native image header exceeds decode policy", category="policy")
    for _ in range(count):
        start = position
        name, variant = string(), uint()
        if name not in _TYPES:
            fail("NATIVE_IMAGE_HEADER_UNSUPPORTED", "Unknown native image field remains opaque", category="unsupported", offset=start)
        if name in fields:
            fail("NATIVE_IMAGE_HEADER_DUPLICATE", "Native image header repeats a field", offset=start)
        if variant != _TYPES[name] or take(1) != b"\0":
            fail("NATIVE_IMAGE_HEADER_UNSUPPORTED", "Native image variant type/null marker is unsupported", category="unsupported", offset=start)
        value = string() if variant == 10 else int.from_bytes(take(8 if variant in (4, 5) else 4), "big", signed=True)
        fields[name] = dict(variant=variant, value=value, offset=start, size=position - start)
    values = {name: item["value"] for name, item in fields.items()}
    fmt = values.get("format")
    expected = set(_TYPES) - {"ICCdataSize"}
    if set(values) - {"ICCdataSize"} != expected or values.get("version") != "v2" or values.get("compression") != "lz4" or fmt not in _LAYOUTS:
        fail("NATIVE_IMAGE_LAYOUT_UNSUPPORTED", "Native image version, compression, fields or pixel layout is unsupported", category="unsupported")
    depth, components, color, flags, alpha = _LAYOUTS[fmt]
    if fmt == 'LUM16' and values['flags'] == 0:
        color = None  # The source byte order for this observed variant is not established.
    elif values['flags'] != flags:
        fail("NATIVE_IMAGE_LAYOUT_UNSUPPORTED", "Native image flags are outside the observed layouts", category="unsupported")
    if values['alphaFormat'] not in ((1,2) if fmt == 'BGRA8' else (alpha,)):
        fail("NATIVE_IMAGE_LAYOUT_UNSUPPORTED", "Native alpha format is outside the observed layouts", category="unsupported")
    return fields, values, position, (depth, components, color)


@dataclass(frozen=True)
class NativeImage:
    resource_id: str | None
    source: dict
    binding: dict
    native_fields: dict
    header_size: int
    image: dict
    pixels: bytes
    opaque_samples: bool | None
    codec: dict
    icc_profile: bytes = b''
    icc_offset: int | None = None

    def __post_init__(self):
        for name in ("source", "binding", "native_fields", "image", "codec"):
            object.__setattr__(self, name, freeze(plain(getattr(self, name))))

    def to_png(self, *, alpha_mode=None, policy=None, cancel=None):
        """Encode stored numeric samples; does not evaluate a material or transform color."""
        policy = policy if policy is not None else ExportPolicy()
        _check_png(self, alpha_mode)
        return _png_bytes(self, policy, ExportBudget(policy, cancel))

    def to_dict(self, *, embed_pixels=False, max_embed_bytes=1024**2, _check=lambda: None):
        if type(embed_pixels) is not bool or type(max_embed_bytes) is not int or max_embed_bytes < 0:
            raise ValueError("embed_pixels must be boolean and max_embed_bytes nonnegative")
        _check()
        samples = dict(size=len(self.pixels), sha256=hashlib.sha256(self.pixels).hexdigest(),
                       order="rgba" if self.image["has_alpha"] else "luminance", byte_order="big" if self.image["bit_depth"] == 16 else "single_byte")
        if self.image["color_type"] is None:
            samples.update(byte_order="unknown", sample_type="native_" + self.native_fields['format']['value'])
        if embed_pixels:
            if len(self.pixels) > max_embed_bytes:
                fail("EMBED_LIMIT", "Decoded image samples exceed embedding policy", category="policy")
            samples.update(encoding="base64", data=base64.b64encode(self.pixels).decode("ascii"))
        result = dict(schema_version="1.0", kind="uspp-native-image", status="decoded", resource_id=self.resource_id,
            source=plain(self.source), binding=plain(self.binding), native_fields=plain(self.native_fields), header_size=self.header_size,
            image=plain(self.image), samples=samples, opaque_samples=self.opaque_samples, color_space=None,
            alpha_interpretation=None, evaluated=False, codec=plain(self.codec),
            binary_data="embedded_samples" if embed_pixels else "decoded_samples_omitted", embedded_bytes=len(self.pixels) if embed_pixels else 0)
        if self.icc_profile:
            result['icc_profile'] = dict(size=len(self.icc_profile),sha256=hashlib.sha256(self.icc_profile).hexdigest(),
                                         source_offset=self.icc_offset)
            if len(self.icc_profile) <= max_embed_bytes:
                result['icc_profile'].update(encoding='base64',data=base64.b64encode(self.icc_profile).decode('ascii'))
        return result


def _check_png(image, alpha_mode):
    if alpha_mode not in (None, "opaque", "straight", "premultiplied"):
        raise ValueError("alpha_mode must be opaque, straight, premultiplied or None")
    if image.image["color_type"] is None:
        fail("NATIVE_IMAGE_PNG_UNSUPPORTED", "PNG cannot preserve this native sample representation; use decoded sample bytes or raw extraction", category="unsupported")
    if alpha_mode == "premultiplied":
        fail("NATIVE_ALPHA_UNSUPPORTED", "PNG export does not unpremultiply or guess alpha semantics", category="unsupported")
    if not image.opaque_samples and alpha_mode is None:
        fail("NATIVE_ALPHA_UNKNOWN", "Non-opaque image samples need an explicit straight-alpha assertion", category="unsupported")
    if alpha_mode == "opaque" and not image.opaque_samples:
        fail("NATIVE_ALPHA_MISMATCH", "Stored alpha samples contradict the opaque assertion", category="unsupported")


def _png_bytes(image, policy, budget):
    try:
        import png
    except ImportError as exc:
        from .diagnostics import USPPError
        raise USPPError("PNG_DEPENDENCY", "Install universal-spp-sdk[images] for PNG export", category="unsupported") from exc
    info = image.image
    class Output(io.BytesIO):
        def write(self, data):
            budget.check()
            if self.tell() + len(data) > min(policy.max_image_bytes, policy.max_output_bytes):
                fail("EXPORT_OUTPUT_LIMIT", "Encoded PNG exceeds output policy", category="policy")
            return super().write(data)
    stride = info["width"] * info["components"] * (info["bit_depth"] // 8)
    def rows():
        for row in range(info["height"]):
            budget.check()
            yield memoryview(image.pixels)[row * stride:(row + 1) * stride]
    with Output() as output:
        png.Writer(info["width"], info["height"], bitdepth=info["bit_depth"],
                   greyscale=info["components"] < 3, alpha=info["has_alpha"],
                   compression=6).write_packed(output, rows())
        return output.getvalue()


def decode_embedded_image(archive, resource, *, policy=None, decode_policy=None, cancel=None):
    if not isinstance(resource, EmbeddedResource):
        raise TypeError("resource must be EmbeddedResource")
    return _decode_image(archive, resource=resource, policy=policy, decode_policy=decode_policy, cancel=cancel)


def decode_image_dataset(archive, dataset, *, policy=None, decode_policy=None, cancel=None):
    """Decode an explicitly selected logical dataset without asserting a TOC association."""
    if not isinstance(dataset, str) or not dataset:
        raise ValueError("dataset must be an explicit logical dataset path")
    return _decode_image(archive, dataset=dataset, policy=policy, decode_policy=decode_policy, cancel=cancel)


def _decode_image(archive, *, resource=None, dataset=None, policy=None, decode_policy=None, cancel=None):
    archive._ensure_supported()
    policy = policy if policy is not None else ExportPolicy()
    decode_policy = decode_policy if decode_policy is not None else DecodePolicy()
    if not isinstance(policy, ExportPolicy) or not isinstance(decode_policy, DecodePolicy):
        raise TypeError("policies must be ExportPolicy and DecodePolicy")
    budget = ExportBudget(policy, cancel)
    deadline = time.monotonic() + decode_policy.max_milliseconds / 1000
    def check():
        budget.check()
        if time.monotonic() >= deadline:
            fail("NATIVE_IMAGE_TIMEOUT", "Native image decode deadline exceeded", category="policy")
    class Checkpoint:
        def is_set(self):
            check()
            return False
    check()
    source = resource.source if resource is not None else archive._fingerprint(check)
    reference = resource.payload if resource is not None else _dataset_reference(archive, dataset)
    if resource is not None and resource.type_name != "Alg::ResourceImage":
        fail("NATIVE_IMAGE_TYPE_UNSUPPORTED", "Selected resource is not a declared image resource", category="unsupported")
    if reference is not None and reference["present"] and reference["size"] > min(policy.max_image_bytes, decode_policy.max_bytes):
        fail("NATIVE_IMAGE_BYTE_LIMIT", "Native image payload exceeds input policy", category="policy")
    if resource is None and not reference["present"]:
        fail("NATIVE_IMAGE_DATASET_MISSING", "Selected logical dataset has no image payload", category="missing_resource", dataset=dataset)
    chunks = []
    # Native storage is input; the encoded-file limit belongs to its writer.
    read_policy = replace(policy, max_output_bytes=min(policy.max_image_bytes, decode_policy.max_bytes))
    reader = resource.open_payload(archive, export_policy=read_policy, cancel=Checkpoint()) if resource is not None else _ResourceReader(archive, reference, source, read_policy, Checkpoint())
    with reader:
        while chunk := reader.read(min(1024**2, archive.policy.max_read_bytes)):
            check()
            chunks.append(chunk)
        binding = reader.binding()
    raw = b"".join(chunks)
    del chunks
    fields, values, offset, (depth, components, color) = _header(raw, decode_policy, check)
    width, height = values["width"], values["height"]
    if width <= 0 or height <= 0 or width > 0x7fffffff or height > 0x7fffffff:
        fail("NATIVE_IMAGE_DIMENSIONS", "Native image dimensions are invalid")
    if width * height > policy.max_image_pixels:
        fail("IMAGE_PIXEL_LIMIT", "Native image dimensions exceed policy", category="policy")
    stride = width * components * (depth // 8)
    size = stride * height
    if values["pitch"] != stride or values["dataSizeRaw"] != size:
        fail("NATIVE_IMAGE_SIZE", "Native image pitch/raw size does not match the declared pixel layout")
    if size > min(policy.max_image_bytes, policy.max_total_image_bytes, 0x7fffffff):
        fail("NATIVE_IMAGE_BYTE_LIMIT", "Decoded native image samples exceed policy", category="policy")
    icc_size = values.get('ICCdataSize',0)
    if icc_size < 0 or values["dataSizeLZ4"] <= 0 or values["dataSizeLZ4"] != len(raw) - offset - icc_size:
        fail("NATIVE_IMAGE_COMPRESSED_SIZE", "Native compressed block size differs from the header")
    block, codec = _codec()
    icc_offset = offset + values['dataSizeLZ4']
    icc_profile = raw[icc_offset:]
    check()
    try:
        pixels = block.decompress(memoryview(raw)[offset:icc_offset], uncompressed_size=size)
    except (block.LZ4BlockError, ValueError, OverflowError):
        fail("NATIVE_IMAGE_COMPRESSED_INVALID", "Native image LZ4 block is invalid for its bounded raw size")
    check()
    del raw
    if len(pixels) != size:
        fail("NATIVE_IMAGE_SIZE", "Native image decompressed size differs from its pixel layout")
    opaque = None if color is None else True
    if color is not None:
        canonical = bytearray(pixels)
        for start in range(0, size, 256 * 1024):
            check()
            stop = min(size, start + 256 * 1024)
            chunk = pixels[start:stop]
            if depth == 8 and components == 4:
                canonical[start:stop:4] = chunk[2::4]
                canonical[start + 2:stop:4] = chunk[0::4]
                opaque = opaque and chunk[3::4].count(255) == len(chunk) // 4
            elif depth == 16:
                canonical[start:stop:2] = chunk[1::2]
                canonical[start + 1:stop:2] = chunk[0::2]
                if components == 4:
                    opaque = opaque and chunk[6::8].count(255) == len(chunk) // 8 and chunk[7::8].count(255) == len(chunk) // 8
    if archive._fingerprint(check) != plain(source):
        fail("SOURCE_CHANGED", "Source changed during image decoding", category="unsupported")
    image = dict(width=width, height=height, bit_depth=depth, color_type=color, components=components, has_alpha=components == 4)
    result = NativeImage(resource.id if resource is not None else None, source, binding, fields, offset, image, pixels if color is None else bytes(canonical), opaque, codec,
                         icc_profile,icc_offset if icc_profile else None)
    return result
