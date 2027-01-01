"""The .uspp container: an ordinary ZIP file whose JSON says what each member is."""
from contextlib import contextmanager
import hashlib
import io
import json
import lzma
from pathlib import Path
import zipfile
import zlib
from . import image
from .errors import Limits, USPPError, check, fail

RASTERS = "raster/manifest.json"
FORMATS = (1, 2, 3)  # Archives that do not say are 1. Since 3, images can be stored as JPEG XL.


@contextmanager
def new_file(output):
    """A new file that never replaces another, and disappears again if the work fails."""
    path = Path(output).absolute()
    try:
        stream = path.open("xb")
    except FileExistsError:
        fail("OUTPUT_EXISTS", "Output already exists; choose a new name", path=str(path))
    try:
        with stream:
            yield stream
    except BaseException:
        path.unlink()
        raise


class _Source(io.FileIO):
    """ZipFile reads the whole directory in one call, so bounding a read bounds the directory."""
    limit = 0

    def read(self, size=-1):
        if size > self.limit:
            fail("LIMIT", "The ZIP directory is too large")
        return super().read(size)


class Archive:
    """Bounded access to a .uspp. Use it in a with block, from one thread."""
    def __init__(self, path, *, limits=Limits(), cancel=None):
        self.path, self.limits, self.cancel = Path(path).resolve(), limits, cancel
        self._source = _Source(self.path)
        self._source.limit = limits.max_json_bytes
        try:
            self._zip, self.members = zipfile.ZipFile(self._source), {}
            for info in self._zip.infolist():
                info.filename = info.orig_filename  # Exact names, also on Windows.
                if self.members.setdefault(info.filename, info) is not info:
                    fail("ARCHIVE_INVALID", "Two members have the same name", member=info.filename)
            if sum(info.file_size for info in self.members.values()) > limits.max_total_bytes:
                fail("LIMIT", "The archive's contents are too large")
            self.manifest = self.json("manifest.json")
            if self.format not in FORMATS:
                fail("VERSION_UNSUPPORTED", "This .uspp was saved by a newer version; update the SDK to open it")
            self.datasets = self.json("datasets.json")  # Dataset path -> what the archive says about it.
            if not all(isinstance(info, dict) for info in self.datasets.values()):
                fail("JSON_INVALID", "Dataset entries must be objects", member="datasets.json")
        except BaseException as error:
            self.close()
            if isinstance(error, (zipfile.BadZipFile, EOFError, UnicodeError, NotImplementedError)):
                raise USPPError("ARCHIVE_INVALID", "This is not a readable .uspp archive") from error
            raise

    @property
    def format(self):
        return self.manifest.get("format_version", 1)

    def chunks(self, name):
        """Yield a member's bytes, checked against its checksum and declared size."""
        info = self.members.get(name) if isinstance(name, str) else None
        if info is None or info.is_dir():
            fail("MEMBER_MISSING", "The archive has no such member", member=name)
        size = 0
        try:
            with self._zip.open(info) as stream:
                while chunk := stream.read(1024**2):
                    check(self.cancel)
                    size += len(chunk)
                    yield chunk
        except (zipfile.BadZipFile, EOFError, NotImplementedError, OSError, RuntimeError, lzma.LZMAError, zlib.error) as error:
            raise USPPError("MEMBER_UNREADABLE", "The member is damaged, encrypted or uses unknown compression", member=name) from error
        if size != info.file_size:
            fail("MEMBER_UNREADABLE", "The member differs from its declared size", member=name)

    def read(self, name, limit=None):
        info = self.members.get(name) if isinstance(name, str) else None
        if info is not None and info.file_size > (limit or self.limits.max_read_bytes):
            fail("LIMIT", "The member is too large to read at once; use chunks()", member=name)
        return b"".join(self.chunks(name))

    def member(self, dataset):
        """The name of the member that holds a dataset's data, or the start of an image stored as JPEG XL."""
        if dataset not in self.datasets:
            fail("DATASET_MISSING", "The project has no such dataset", dataset=dataset)
        return (self.datasets[dataset].get("image") or self.datasets[dataset]).get("data_file")

    def read_dataset(self, dataset):
        return b"".join(self.dataset_chunks(dataset, self.limits.max_read_bytes))

    def dataset_chunks(self, dataset, limit=None):
        """Yield a dataset's bytes as Painter stored them."""
        member = self.member(dataset)
        if not (stored := self.datasets[dataset].get("image")):
            yield from [self.read(member, limit)] if limit else self.chunks(member)
            return
        raw = image.restore(self.read(member), stored.get("level"), [self.read(name) for name in stored["pixels"]], self.limits)
        if hashlib.sha256(raw).hexdigest() != stored["sha256"]:
            fail("MEMBER_UNREADABLE", "This release of the image libraries cannot restore the exact bytes", dataset=dataset)
        yield raw

    def dataset_digest(self, dataset):
        stored = self.datasets[dataset].get("image")
        return stored["sha256"] if stored else self.digest(self.member(dataset))

    def json(self, name):
        try:
            value = json.loads(self.read(name, self.limits.max_json_bytes))
        except (ValueError, RecursionError) as error:
            raise USPPError("JSON_INVALID", "Malformed JSON document", member=name) from error
        if not isinstance(value, dict):
            fail("JSON_INVALID", "Expected a JSON object", member=name)
        return value

    def digest(self, name):
        digest = hashlib.sha256()
        for chunk in self.chunks(name):
            digest.update(chunk)
        return digest.hexdigest()

    def problems(self):
        """Read everything and return what is wrong, as a list of USPPError."""
        found, digests = [], {}
        for name, info in self.members.items():
            if not info.is_dir():
                try:
                    digests[name] = self.digest(name)
                except USPPError as error:
                    if error.stops:
                        raise
                    found.append(error)
        for path, info in self.datasets.items():
            stored = info.get("image")
            names = [stored.get("data_file"), *stored.get("pixels", [])] if stored else [info.get("data_file")]
            member = self.members.get(str(names[0]))
            if not all(str(name) in self.members for name in names):
                found.append(USPPError("MEMBER_MISSING", "The dataset's data is missing", dataset=path))
            elif not stored and info.get("size", member.file_size) != member.file_size:
                found.append(USPPError("SIZE_MISMATCH", "The dataset's data has the wrong size", dataset=path))
        try:
            for asset in self.json(RASTERS).get("assets", []) if RASTERS in self.members else []:
                name = asset["archive_path"]
                if name not in self.members:
                    found.append(USPPError("MEMBER_MISSING", "A captured raster is missing", member=name))
                elif name in digests and asset.get("sha256", digests[name]).lower() != digests[name]:
                    found.append(USPPError("HASH_MISMATCH", "A captured raster was changed", member=name))
        except (USPPError, LookupError, TypeError, AttributeError):
            found.append(USPPError("JSON_INVALID", "The raster list is malformed", member=RASTERS))
        return found

    def write(self, output, replace=()):
        """Copy the archive to a new file, replacing or adding the given members' bytes."""
        replace = dict(replace)
        with new_file(output) as stream, zipfile.ZipFile(stream, "w") as target:
            target.comment = self._zip.comment
            for name in dict.fromkeys([*self.members, *replace]):
                old = self.members.get(name)
                info = zipfile.ZipInfo(name, old.date_time if old else (1980, 1, 1, 0, 0, 0))
                info.filename = name
                info.compress_type = old.compress_type if old else zipfile.ZIP_DEFLATED
                info.file_size = len(replace[name]) if name in replace else old.file_size
                if old:
                    info.external_attr, info.create_system, info.comment = old.external_attr, old.create_system, old.comment
                with target.open(info, "w", force_zip64=info.file_size >= 2**31) as member:
                    for chunk in [replace[name]] if name in replace else [] if info.is_dir() else self.chunks(name):
                        member.write(chunk)
        return Path(output).absolute()

    def close(self):
        if hasattr(self, "_zip"):
            self._zip.close()
        self._source.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
