"""Adds PNG images to a project as Painter's own image resources, in the form Painter 8 and newer read."""
import hashlib
import struct

import h5py
import lz4.block
import mmh3
import numpy as np
import pyspng

TOC, IMAGES = "resources.toc", "Alg::ResourceImage"
META_END = bytes.fromhex("010000000100000049921d6a0000000048bad102f6786fd372f65a8d42ca73c4")


def checksum(data):
    """The m3_x64_128 attribute that Painter checks."""
    return np.array(mmh3.hash64(data, 0xF13A0239, signed=False), dtype=np.uint64)


def _text(text):
    data = text.encode("utf-16-be")
    return struct.pack(">I", len(data)) + data


def _texts(texts):
    return struct.pack(">I", len(texts)) + b"".join(map(_text, texts))


def write_map(**values):
    """A Qt map of variants, given as (Qt type number, value)."""
    out = struct.pack(">I", len(values))
    for name, (kind, value) in values.items():
        if kind in (2, 3, 4, 5):
            value = struct.pack(">i" if kind < 4 else ">q", value)
        elif kind == 10:
            value = _text(value)
        elif kind == 11:
            value = _texts(value)
        elif kind == 12:
            value = struct.pack(">I", len(value)) + value
        out += _text(name) + struct.pack(">IB", kind, 0) + value
    return out


def read_map(data):
    """The map at the start of data as write_map takes it, and the bytes after it."""
    at, values = 4, {}

    def take(form):
        nonlocal at
        at += struct.calcsize(form)
        return struct.unpack_from(form, data, at - struct.calcsize(form))[0]

    def text():
        size = take(">I")
        return take(f">{size}s").decode("utf-16-be")

    for _ in range(int.from_bytes(data[:4], "big")):
        name, kind, _ = text(), take(">I"), take("B")
        if kind not in (2, 3, 4, 5, 10):
            raise ValueError(f"{name} has an unknown type")
        values[name] = kind, text() if kind == 10 else take(">i" if kind < 4 else ">q")
    return values, data[at:]


def compress(image, level=9):
    return lz4.block.compress(np.ascontiguousarray(image), mode="high_compression", compression=level, store_size=False)


def pixels(png):
    """The pixels of a PNG as rows of blue, green, red and alpha bytes, of 16 bit RGBA, or of 16 bit gray."""
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR":
        raise ValueError("The image is not a PNG")
    depth, color = png[24:26]
    if depth not in (8, 16):
        raise ValueError(f"PNG images need 8 or 16 bits per sample, not {depth}")
    form = pyspng.c.SPNG_FMT_RGBA8 if depth == 8 else pyspng.c.SPNG_FMT_RGBA16 if color else pyspng.c.SPNG_FMT_GA16
    try:
        image = pyspng.c.spng_decode_image_bytes(png, form, pyspng.c.SPNG_DECODE_TRNS)
    except Exception as problem:
        raise ValueError(f"The PNG cannot be decoded: {problem}") from problem
    return image[..., [2, 1, 0, 3]] if depth == 8 else image if color else image[..., 0]


def painter_image(png):
    image = pixels(png)
    height, width = image.shape[:2]
    name, flags, alpha = ("BGRA8", 0, 2) if image.itemsize == 1 else ("LUM16", 2, 2) if image.ndim == 2 else ("RGBA16", 0, 1)
    packed = compress(image)
    color_profile = {"ICCdataSize": (3, 0)} if name == "BGRA8" else {}
    return write_map(width=(3, width), version=(10, "v2"), pitch=(4, image.nbytes // height), height=(3, height),
                     format=(10, name), flags=(3, flags), dataSizeRaw=(5, image.nbytes), dataSizeLZ4=(5, len(packed)),
                     compression=(10, "lz4"), colorSpace=(2, 0), alphaFormat=(2, alpha), **color_profile) + packed


class Bitmap:
    """An image that is ready to be stored, and the url that the project's objects refer to it by."""

    def __init__(self, png, name):
        self.data = painter_image(png)
        self.token = hashlib.sha1(self.data).hexdigest() + ".image"
        self.url = f"/Universal SPP Raster {name}?version={self.token}"

    def store(self, file):
        meta = write_map(local_unversioned_keys=(11, []), relative_shelf_path=(10, "/"), resource_usage=(5, 16),
                         resource_version=(12, self.token.encode())) + META_END
        _store(file.require_group("resources"), self.token, self.data)
        _store(file.require_group("resources/.alg_meta"), self.token, meta)
        contents = read_toc(file[TOC][()].tobytes()) if TOC in file else {}
        urls = contents.setdefault(IMAGES, [])
        if self.url not in urls:
            urls.append(self.url)
        _store(file, TOC, write_toc(contents))


def read_toc(data):
    at = 0

    def number():
        nonlocal at
        at += 4
        return int.from_bytes(data[at - 4:at], "big")

    def text():
        nonlocal at
        size = number()
        at += size
        return data[at - size:at].decode("utf-16-be")

    return {text(): [text() for _ in range(number())] for _ in range(number())} if data else {}


def write_toc(contents):
    return struct.pack(">I", len(contents)) + b"".join(_text(kind) + _texts(urls) for kind, urls in contents.items())


def _store(group, name, data):
    """Write a dataset. One that exists keeps its storage properties and attributes."""
    values = np.frombuffer(data, dtype=np.uint8)
    if name not in group:
        new = group.create_dataset(name, data=values, chunks=(min(len(data), 0x10000),) if len(data) > 0x8000 else None)
    else:
        old = group[name]
        if old.dtype != np.uint8 or old.ndim != 1:
            raise ValueError(f"Unsupported resource dataset layout: {old.name}")
        limit = h5py.h5s.UNLIMITED if old.maxshape[0] is None else max(old.maxshape[0], len(data))
        del group[name]  # Its data stays readable as long as `old` is open.
        new = h5py.Dataset(h5py.h5d.create(group.id, name.encode(), old.id.get_type(),
                                          h5py.h5s.create_simple(values.shape, (limit,)), dcpl=old.id.get_create_plist()))
        new[...] = values
        for key in old.attrs:
            attribute = old.attrs.get_id(key)
            h5py.h5a.create(new.id, key.encode(), attribute.get_type(), attribute.get_space()).write(
                np.asarray(old.attrs[key], dtype=attribute.dtype))
    new.attrs.modify("m3_x64_128", checksum(data))
