"""The .uspp file: a ZIP with every dataset of a project, what describes them, and captured pixels."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zipfile

from . import images
from .capture_plan import STACK
from .hbo import is_hbo

CAPTURES, BUDGET = "raster/manifest.json", 512 * 1024 * 1024

# 1: archives that do not say. 2: every dataset is a member. 3: images can be stored as JPEG XL, and members as LZMA.
FORMAT = 3


@contextmanager
def replacing(source, output):
    """A temporary path that becomes the output when everything went well."""
    source, output = Path(source), Path(output)
    if output.exists() and os.path.samefile(source, output):
        raise ValueError("The output cannot replace the source project")
    output.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".uspp-", suffix=output.suffix, dir=output.parent)
    os.close(handle)
    try:
        yield name
        os.replace(name, output)
    finally:
        Path(name).unlink(missing_ok=True)


class Archive(zipfile.ZipFile):
    def __init__(self, path):
        super().__init__(path)
        self.manifest = self.json("manifest.json")
        self.metadata = self.json("metadata.json", {})
        self.datasets = self.json("datasets.json", {})

    def json(self, name, default=None):
        if default is not None and name not in self.NameToInfo:
            return default
        return json.loads(self.read(name))

    @property
    def format(self):
        return self.manifest.get("format_version", 1)

    @property
    def version(self):
        """The Painter version that saved the project, such as '12.1' or '12.1.5', or None."""
        for version in (self.manifest.get("created_version"), self.metadata.get("painter_version")):
            if version and version.get("major") is not None:
                parts = [version["major"], version.get("minor") or 0, version.get("patch")]
                return ".".join(str(part) for part in parts if part is not None)

    def image(self, dataset):
        """How an image is stored, or None for datasets that are a member as they are."""
        return self.datasets.get(dataset, {}).get("image")

    def payload(self, dataset):
        """The member that holds a dataset, or the start of an image. Early archives do not record it."""
        entry = self.image(dataset) or self.datasets.get(dataset, {})
        return entry.get("data_file") or f"data/{dataset.replace('/', '_')}.bin"

    def image_parts(self, dataset):
        image = self.image(dataset)
        return self.read(image["data_file"]), image["level"], [self.read(name) for name in image["pixels"]]

    def data(self, dataset):
        if image := self.image(dataset):
            return images.restore(*self.image_parts(dataset), image["sha256"])
        return self.read(self.payload(dataset))

    def start(self, dataset, size):
        with self.open(self.payload(dataset)) as payload:
            return payload.read(size)

    def is_hbo(self, dataset):
        return is_hbo(self.start(dataset, 4))

    @property
    def captures(self):
        return self.json(CAPTURES, _captures())


def _captures(requests=(), skipped=()):
    return {"version": 1, "requests": list(requests), "skipped_requests": list(skipped), "assets": [], "warnings": []}


def needed_requests(captures, requests):
    """The plugin skips the captures of texture sets that no mesh uses."""
    unused = {skipped.get("request_id") for skipped in captures.get("skipped_requests", ())
              if skipped.get("reason") == "unused_texture_set"}
    return [request for request in requests if request["id"] not in unused]


def summarize(captures, requests):
    """Whether the archive has the pixels that these requests ask for."""
    requests = needed_requests(captures, requests)
    captured = {asset.get("request_id") for asset in captures["assets"]}
    missing = [request for request in requests if request["id"] not in captured]
    return {
        "raster_required": bool(requests),
        "raster_request_count": len(requests),
        "raster_available": bool(requests) and not missing,
        "missing_raster_fallbacks": missing,
        "editable_loss": sorted({STACK for request in requests if request.get("scope") == STACK}),
        "raster_asset_count": len(captures["assets"]),
        "raster_warnings": captures.get("warnings", []),
    }


def add_captures(archive, folder=None, budget=BUDGET):
    """Store the images that the plugin captured into a folder, each only once. All must be there."""
    captures = _captures()
    if folder:
        manifest = next((path for path in (Path(folder, CAPTURES), Path(folder, "manifest.json")) if path.exists()), None)
        if not manifest:
            raise ValueError("The capture folder has no manifest.json")
        found = json.loads(manifest.read_text("utf-8"))
        if found.get("warnings"):
            raise ValueError("Raster capture reported failures: " + "; ".join(found["warnings"]))
        captures = _captures(found.get("requests", ()), found.get("skipped_requests", ()))
        for asset in found.get("assets", ()):
            asset = dict(asset)
            name = asset.pop("path", None) or asset.pop("file", None)
            if not name:
                raise ValueError(f"The capture for {asset.get('request_id')} has no path")
            data, kind = (manifest.parent / name).read_bytes(), Path(name).suffix.lower() or ".png"
            digest = hashlib.sha256(data).hexdigest()
            member = next((known["archive_path"] for known in captures["assets"] if known["sha256"] == digest), None)
            if not member:
                budget -= len(data)
                if budget < 0:
                    raise ValueError(f"Raster budget exceeded by {name}; the required capture was not packed")
                member = f"raster/assets/{digest}{kind}"
                archive.writestr(member, data)
            mime = asset.get("mime") or ("image/png" if kind == ".png" else "application/octet-stream")
            captures["assets"].append(asset | dict(sha256=digest, size=len(data), archive_path=member, mime=mime))
        if missing := summarize(captures, captures["requests"])["missing_raster_fallbacks"]:
            raise ValueError("Required raster captures were not packed: " + ", ".join(request["id"] for request in missing))
    archive.writestr(CAPTURES, json.dumps(captures, indent=2))
    return captures
