"""Turns a .spp project into a .uspp archive that can be built for any Painter version."""
from datetime import datetime
import hashlib
import itertools
import json
from pathlib import Path
import struct
import zipfile
import zlib

import h5py

from . import images, native, progress, settings
from .archive import BUDGET, FORMAT, add_captures, replacing
from .hbo import is_hbo
from .profile import version_label, versions_below

TOOL_VERSION = "1.0.0"
SMALL = 4 * 1024 * 1024  # LZMA packs these a third smaller, but is too slow for more.


def pack(source, output, *, captures=None, budget=BUDGET):
    progress(-1, "Reading project…")
    with h5py.File(source) as file:
        groups, datasets = {}, {}
        structure = _tree(file, "", {h5py.h5o.get_info(file.id).addr}, groups, datasets)
        progress(0.10, "Compressing project…")
        version = None
        if settings.DATASET in datasets:
            version = settings.read_version(b"".join(native.read_blocks(datasets[settings.DATASET])))
        manifest = {
            "version": "1.0", "source_file": str(Path(source)), "extraction_time": datetime.now().isoformat(),
            "dataset_count": len(datasets), "group_count": len(groups), "errors": [],
            "format_version": FORMAT, "tool_version": TOOL_VERSION, "created_version": version, "supports_native_upgrade": True,
        }
        metadata = {"hdf5_version": h5py.version.hdf5_version, "h5py_version": h5py.version.version}
        if version:
            manifest["supported_versions"] = versions_below(version_label(f"{version['major']}.{version['minor']}"))
            metadata["painter_version"] = version
            print("Detected Painter v" + ".".join(map(str, version.values())))
        metadata |= {f"root_{key}": value for key, value in native.describe_attributes(file).items() if value}

        # A higher level costs time and saves little. What is compressed already is stored as it is.
        with images.Ahead(lambda path: _shrink(datasets[path]), filter(_may_be_image, datasets)) as shrunk, \
                replacing(source, output) as temporary, \
                zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for name, value in (("manifest", manifest), ("structure", structure), ("metadata", metadata), ("groups", groups)):
                _write_json(archive, name, value)
            _write_json(archive, "datasets", {
                path: _write_dataset(archive, path, dataset, index, len(datasets), shrunk[path] if path in shrunk else None)
                for index, (path, dataset) in enumerate(datasets.items())})
            add_captures(archive, captures, budget)
    print(f"packed -> {output}")


def _tree(group, path, seen, groups, datasets):
    """What a group holds, for structure.json. Also collects the groups and datasets by path."""
    tree = {"type": "group", "path": path or "/", "attributes": list(group.attrs), "children": {}}
    for name in group:
        below = f"{path}/{name}" if path else name
        if not isinstance(group.get(name, getlink=True), h5py.HardLink):
            raise ValueError(f"Unsupported native link: {below}")
        item = group[name]
        address = h5py.h5o.get_info(item.id).addr
        if address in seen:
            raise ValueError(f"Unsupported aliased or cyclic native link: {below}")
        seen.add(address)
        if isinstance(item, h5py.Group):
            groups[below] = {
                "path": below, **native.describe_attributes(item), "creation_props": native.describe_storage(item),
                "datasets": [name for name, child in item.items() if isinstance(child, h5py.Dataset)],
                "subgroups": [name for name, child in item.items() if isinstance(child, h5py.Group)]}
            tree["children"][name] = _tree(item, below, seen, groups, datasets)
        elif not below.startswith("texture-cache/"):  # Painter computes it again, and it can be most of the file.
            if item.is_virtual or item.external:
                raise ValueError(f"Unsupported dataset stored in another file: {below}")
            datasets[below] = item
            tree["children"][name] = {"type": "dataset", "path": below, "shape": list(item.shape), "dtype": str(item.dtype),
                                      "size": item.size, "attributes": list(item.attrs)}
    return tree


def _write_json(archive, name, value):
    archive.writestr(f"{name}.json", json.dumps(value, indent=2, allow_nan=False), zipfile.ZIP_DEFLATED)


def _may_be_image(path):
    return path.startswith("resources/") and not path.startswith("resources/.alg_meta/")


def _shrink(dataset):
    """An image as its parts and its checksum, when that is smaller."""
    if not 4096 < dataset.nbytes < images.LIMIT:
        return None
    data = b"".join(native.read_blocks(dataset))
    try:
        parts = images.shrink(data)
    except Exception:  # Any resource that is not understood is stored as it is.
        return None
    if parts and sum(map(len, parts[2])) < len(zlib.compress(data, 1)):
        return *parts, hashlib.sha256(data).hexdigest()


def _write_dataset(archive, path, dataset, index, total, image):
    """Store the bytes under a number, because a dataset's name need not be a valid file name."""
    progress(0.10 + 0.88 * index / total, "Compressing  " + path.rsplit("/", 1)[-1])
    entry = {"path": path, "size": int(dataset.nbytes), "dtype": str(dataset.dtype), "is_hbo": False, "hbo_header": None,
             **native.describe_attributes(dataset), "creation_props": native.describe_storage(dataset), "decoded_file": None}
    if image:
        shell, level, files, digest = image
        names = [f"data/{index:08d}.{number}.jxl" for number in range(len(files))]
        archive.writestr(f"data/{index:08d}.bin", shell, zipfile.ZIP_DEFLATED)
        for name, file in zip(names, files):
            archive.writestr(name, file, zipfile.ZIP_STORED)
        # Without a data_file of their own, older converters stop here, and do not take the shell for the whole image.
        return entry | {"image": {"data_file": f"data/{index:08d}.bin", "pixels": names, "level": level, "sha256": digest}}
    member, blocks = f"data/{index:08d}.bin", native.read_blocks(dataset)
    first = next(blocks, b"")
    sample, start = first[:65536], first[:12]
    packed = len(zlib.compress(sample, 1)) > 0.97 * len(sample)
    archive.compression = zipfile.ZIP_STORED if packed else \
        zipfile.ZIP_LZMA if dataset.nbytes <= SMALL else zipfile.ZIP_DEFLATED
    with archive.open(member, "w", force_zip64=dataset.nbytes >= zipfile.ZIP64_LIMIT) as payload:
        for block in itertools.chain([first], blocks):
            payload.write(block)
    entry["data_file"] = member
    if is_hbo(start) and len(start) == 12:
        magic, framing, version = struct.unpack("<III", start)
        entry |= {"is_hbo": True, "hbo_header": {"magic": f"0x{magic:08X}", "version_check": framing, "data_version": version,
                  "format": {0: "v10", 1: "v11"}.get(framing, f"unknown({framing})")}}
    return entry
