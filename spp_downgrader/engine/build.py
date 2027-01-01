"""Builds a .spp project out of a .uspp archive, for the version that saved it or for an older one."""
import io
import os
from pathlib import Path
import struct
import tempfile

import h5py

from . import capture_plan, hbo, images, native, progress, settings, shaders
from .archive import Archive, needed_requests, replacing
from .bitmap import Bitmap, checksum
from .captures import Captures
from .migrate import Migration
from .profile import version_key


def build(source, output, *, profile=None, target=None):
    """Without a profile the project is written exactly as it was."""
    with Archive(source) as archive:
        print(f"Building SPP from: {source}")
        conversion = _Conversion(archive, profile, target) if profile else None
        progress(-1, "Converting to target version…")
        # Painter reads HDF5 files up to format 1.10.
        with replacing(source, output) as temporary, h5py.File(temporary, "w", libver=("earliest", "v110")) as file, \
                _images(archive, conversion and conversion.painter < (9, 1)) as ready:
            _Writer(archive, conversion, ready).write(file)
            for bitmap in conversion.bitmaps.values() if conversion else ():
                bitmap.store(file)
    print(f"Created: {output} ({os.path.getsize(output) / 1024 / 1024:.2f} MB)")


def _images(archive, old):
    """The bytes of every image that is not simply copied, and whether the image changed."""
    def jpeg2000(name):
        return name.startswith("resources/") and "/.alg_meta/" not in name and images.is_jpeg2000(archive.start(name, 1024))

    def get(name):
        if not (old and jpeg2000(name)):
            return archive.data(name), False
        if archive.image(name):
            shell, _, files = archive.image_parts(name)
            return images.plain(shell, images.decode(files)), True
        try:
            parts = images.split(archive.data(name))
            return (images.plain(*parts), True) if parts else (None, False)
        except (KeyError, RuntimeError, ValueError, struct.error) as problem:
            print(f"Warning: {name} will be empty until you bake or import it again: {problem}")
            return None, False
    return images.Ahead(get, (name for name in archive.datasets if archive.image(name) or old and jpeg2000(name)))


class _Conversion:
    """Everything that changes for an older version."""

    def __init__(self, archive, profile, target):
        self.archive, self.profile, self.painter = archive, profile, version_key(target)
        self.version, self.inline = version_key(profile.target), not profile.registry
        self.unreadable_graphs = self._unreadable_graphs()
        self.bitmaps = {}
        requests = {request["id"]: request for request in archive.captures["requests"]
                    if version_key(target) <= version_key(request.get("target") or target)}
        for dataset in capture_plan.DATASETS:
            if dataset in archive.datasets and archive.is_hbo(dataset):
                root = hbo.read(archive.data(dataset))[0]
                requests |= {request["id"]: request for request in capture_plan.plan(root, profile, dataset, target)}
        requests = needed_requests(archive.captures, requests.values())
        captured = {asset.get("request_id") for asset in archive.captures["assets"]}
        missing = [request for request in requests if request["id"] not in captured]
        if missing:  # The plugin announced this, and the rest of the project is still worth having.
            print(f"Warning: {len(missing)} raster fallback(s) are missing; the features they replace may open blank.")
            requests = [request for request in requests if request not in missing]
        self.captures = Captures(requests, self._prepare(requests))

    def _prepare(self, requests):
        """The images of each request. Images that are the same are stored once."""
        prepared = {request["id"]: [] for request in requests}
        for asset in self.archive.captures["assets"]:
            if asset.get("request_id") not in prepared:
                continue
            member = asset.get("archive_path")
            if not member or asset.get("mime", "image/png") != "image/png":
                raise ValueError("A required raster capture is not a PNG in the archive")
            if member not in self.bitmaps:
                self.bitmaps[member] = Bitmap(self.archive.read(member), asset.get("sha256") or asset["request_id"])
            prepared[asset["request_id"]].append(asset | {"url": self.bitmaps[member].url})
        return prepared

    def _unreadable_graphs(self):
        """Painter 8 crashes on Substance graphs that were cooked in a newer format than 6."""
        found = set()
        if self.version[0] != 8:
            return found
        try:
            from py7zr import SevenZipFile
        except ImportError:
            return found
        for dataset in self.archive.datasets:
            if not (dataset.startswith("resources/") and dataset.count("/") == 1 and dataset.endswith(".sbsar")):
                continue
            try:
                with SevenZipFile(io.BytesIO(self.archive.data(dataset))) as bundle, tempfile.TemporaryDirectory() as folder:
                    bundle.extractall(folder)
                    starts = [path.read_bytes()[:8] for path in Path(folder).rglob("*.sbsasm")]
            except Exception:
                continue  # Not a graph that can be checked, so leave it to Painter.
            if any(start[:4] == b"SBAM" and start[6] > 6 for start in starts):
                found.add(dataset.removeprefix("resources/"))
        return found

    def data(self, dataset):
        """The new bytes of a dataset, or None when it stays the same."""
        if dataset == settings.DATASET:
            return settings.write_version(self.archive.data(dataset), self.version, inline=self.inline)
        if self.inline and shaders.is_shader(dataset):
            return shaders.convert(self.archive.data(dataset), self.painter)
        if self.archive.is_hbo(dataset):
            try:
                migration = Migration(dataset, self.archive.data(dataset), self.profile,
                                      unreadable_graphs=self.unreadable_graphs, captures=self.captures)
                data = migration.write()
            except Exception as problem:
                raise ValueError(f"HBO migration failed for {dataset}: {problem}") from problem
            for loss in migration.losses:
                print(f"Warning: {loss}")
            return data


class _Writer:
    def __init__(self, archive, conversion, images):
        self.archive, self.conversion, self.images, self.written = archive, conversion, images, 0
        self.groups, self.fast = archive.json("groups.json"), bool(os.environ.get("SPP_FAST"))

    def write(self, file):
        structure, metadata = self.archive.json("structure.json"), self.archive.metadata
        native.write_attributes(file, {key: metadata.get(f"root_{key}", {}) for key in (
            "attributes", "attributes_dtypes", "attributes_orders")})
        self._children(file, structure)

    def _children(self, parent, tree):
        for name, child in tree.get("children", {}).items():
            if child["type"] == "group":
                self._children(native.create_group(parent, name, self.groups.get(child["path"], {})), child)
            else:
                self._dataset(parent, name, child)

    def _dataset(self, parent, name, tree):
        path, data, changed = tree["path"], None, False
        if path.startswith("texture-cache") and (self.conversion or path not in self.archive.datasets):
            return  # Painter crashes on the cache of another version, and computes it again when there is none.
        self.written += 1
        progress(0.05 + 0.92 * self.written / len(self.archive.datasets), "Writing  " + path.rsplit("/", 1)[-1])
        if self.conversion:
            name = self.conversion.profile.dataset(path).rsplit("/", 1)[-1]
            data = self.conversion.data(path)
            changed = data is not None
        if path in self.images and not changed:
            data, changed = self.images[path]
        payload, saved = self.archive.payload(path), self.archive.datasets.get(path, {})
        size = self.archive.getinfo(payload).file_size if data is None else len(data)
        dataset = native.create_dataset(parent, name, tree.get("dtype", "uint8"), tree.get("shape", ()), size, saved,
                                        changed=changed, fast=self.fast)
        with self.archive.open(payload) if data is None else io.BytesIO(data) as stream:
            native.write_blocks(dataset, stream)
        native.write_attributes(dataset, saved)
        if data is not None and "m3_x64_128" in dataset.attrs:
            dataset.attrs.modify("m3_x64_128", checksum(data))
