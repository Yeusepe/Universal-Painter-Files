"""Synthetic fixtures only: no Painter files, vendor assets, or compatibility claims."""
import hashlib
import json
from pathlib import Path
import zipfile


def archive_file(directory, *, name="fixture.uspp", version=2, members=None,
                 manifest=None, datasets=None, rasters=None, compression=zipfile.ZIP_STORED):
    payload = b"\x00\x01synthetic dataset\xff"
    image = b"synthetic capture bytes, not an evaluated image"
    records = {
        "manifest.json": json.dumps(manifest if manifest is not None else {"format_version": version,
            "created_version": {"major": 12, "minor": 1}, "source_file": r"C:\private\project.spp"}),
        "datasets.json": json.dumps(datasets if datasets is not None else {"paint/document.bin": {
            "path": "paint/document.bin", "size": len(payload), "data_file": "payloads/original.dat",
            "is_hbo": False, "unknown_dataset_field": {"value": 7}}}),
        "payloads/original.dat": payload,
        "metadata.json": json.dumps({"painter_version": {"major": 12, "minor": 1}}),
        "groups.json": "{}",
        "structure.json": "{}",
        "unknown/retained.dat": b"opaque extension",
    }
    if rasters is True:
        rasters = {"version": 1, "requests": [{"id": "r1", "scope": "mask", "channel": "roughness"}, {"id": "r2"}],
                   "assets": [{"request_id": "r1", "archive_path": "raster/assets/capture.bin",
                               "sha256": hashlib.sha256(image).hexdigest(), "size": len(image)}]}
        records["raster/assets/capture.bin"] = image
    if rasters is not None:
        records["raster/manifest.json"] = json.dumps(rasters)
    records.update(members or {})
    path = Path(directory) / name
    with zipfile.ZipFile(path, "w", compression=compression) as stream:
        for key, value in records.items():
            if value is not None:
                stream.writestr(key, value)
    return path
