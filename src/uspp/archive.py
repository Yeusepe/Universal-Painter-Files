"""The .uspp container: bounded reads, validation, extraction and preserving writes."""
from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
from types import MappingProxyType
import zipfile
import zlib
from ._io import LimitedWriter, freeze, load_json, plain, portable_key, staged_directory, staged_file
from ._zip import PayloadReader, check_members, preflight
from .errors import Budget, Diagnostic, Limits, USPPError, fail

RASTERS = "raster/manifest.json"
DOCUMENTS = ("manifest.json", "datasets.json", "metadata.json", "structure.json", "groups.json", RASTERS)


@dataclass(frozen=True)
class MemberInfo:
    name: str
    size: int
    compressed_size: int
    is_directory: bool


@dataclass(frozen=True)
class DatasetInfo:
    path: str
    data_file: str | None
    size: int | None
    metadata: Mapping


@dataclass(frozen=True)
class RasterAsset:
    archive_path: str | None
    request_id: str | None
    sha256: str | None
    size: int | None
    metadata: Mapping


@dataclass(frozen=True)
class ValidationReport:
    diagnostics: tuple[Diagnostic, ...]
    verified_members: int = 0
    verified_hashes: int = 0

    @property
    def status(self):
        errors = [d for d in self.diagnostics if d.severity == "error"]
        if any(d.category != "unsupported" for d in errors):
            return "invalid"
        return "unsupported" if errors else "valid"

    @property
    def valid(self):
        return self.status == "valid"

    def to_dict(self):
        return dict(status=self.status, verified_members=self.verified_members,
                    verified_hashes=self.verified_hashes, diagnostics=[d.to_dict() for d in self.diagnostics])


def _object(value, member):
    if not isinstance(value, Mapping):
        fail("JSON_SHAPE", "Expected a JSON object", member=member)
    return value


class Archive:
    """Use Archive.open() in a with block. A handle and its streams are single-threaded.

    Payloads are never read on open. Unknown members, dataset fields and versions
    stay readable and are copied unchanged by write().
    """
    @classmethod
    def open(cls, path, *, limits=None, cancel=None):
        self = cls()
        self.path, self.limits, self.cancel = Path(path).resolve(), limits or Limits(), cancel
        self._closed, self._streams, self._documents = False, set(), {}
        self._diagnostics, self._datasets, self._rasters = [], {}, ()
        self._raster_error = self._source = self._zip = None
        try:
            self._source = self.path.open("rb")
            self._stat = os.fstat(self._source.fileno())
            preflight(self._source, self.limits)
            self._zip = zipfile.ZipFile(self._source)
            self._members = check_members(self._zip, self.limits)
            self._load()
            return self
        except (zipfile.BadZipFile, EOFError, UnicodeError, zlib.error) as error:
            self.close()
            raise USPPError("INVALID_ZIP", "Archive ZIP structure is invalid") from error
        except BaseException:
            self.close()
            raise

    def _load(self):
        manifest = _object(self.read_json("manifest.json"), "manifest.json")
        version = manifest.get("format_version")
        self.supported = (type(version) is int and version == 2
                          or "format_version" not in manifest and manifest.get("version") == "1.0")
        if not self.supported:
            self._note("CONTAINER_UNSUPPORTED", "Container version is not supported; raw members remain readable",
                       category="unsupported", member="manifest.json")
            return
        for path, info in _object(self.read_json("datasets.json"), "datasets.json").items():
            self._datasets[path] = self._dataset(path, _object(info, "datasets.json"))
        if RASTERS in self._members:
            try:
                self._rasters = tuple(self._read_rasters())
            except USPPError as error:
                self._raster_error = error.with_traceback(None)
                self._diagnostics.append(error.diagnostic)

    def _note(self, code, message, **details):
        self._diagnostics.append(Diagnostic(code, message, **details))

    def _reference(self, value, member, dataset=None):
        if not isinstance(value, str) or not value:
            self._note("MISSING_PAYLOAD_REFERENCE", "Payload reference is absent or invalid", member=member, dataset=dataset)
            return None, None
        info = self._members.get(value)
        if info is None or info.is_dir():
            self._note("MISSING_PAYLOAD", "Referenced payload is missing", member=value, dataset=dataset)
            return value, None
        return value, info.file_size

    def _dataset(self, path, info):
        if info.get("path", path) != path:
            self._note("DATASET_PATH_MISMATCH", "Dataset key and declared path disagree", member="datasets.json", dataset=path)
        member, size = self._reference(info.get("data_file"), "datasets.json", path)
        declared = info.get("size")
        if declared is not None and (type(declared) is not int or declared < 0):
            fail("DATASET_SIZE", "Dataset size must be a nonnegative integer", member="datasets.json", dataset=path)
        if None not in (size, declared) and declared != size:
            self._note("DATASET_SIZE_MISMATCH", "Dataset and ZIP payload sizes disagree", member=member, dataset=path)
        return DatasetInfo(path, member, size, info)

    def _read_rasters(self):
        manifest = _object(self.read_json(RASTERS), RASTERS)
        if type(manifest.get("version")) is not int or manifest["version"] != 1:
            fail("RASTER_VERSION_UNSUPPORTED", "Raster manifest version is unsupported", category="unsupported", member=RASTERS)
        for key in ("requests", "assets", "skipped_requests"):
            if not isinstance(manifest.get(key, ()), tuple) or any(not isinstance(v, Mapping) for v in manifest.get(key, ())):
                fail("JSON_SHAPE", f"Raster {key} must be an array of objects", member=RASTERS)
        ids = [request.get("id") for request in manifest.get("requests", ())]
        if any(not isinstance(i, str) or not i for i in ids) or len(set(ids)) != len(ids):
            fail("RASTER_REQUEST_ID", "Raster request IDs must be nonempty and unique", member=RASTERS)
        for item in manifest.get("assets", ()):
            sha, size, request = item.get("sha256"), item.get("size"), item.get("request_id")
            if sha is not None and (not isinstance(sha, str) or len(sha) != 64 or set(sha.lower()) - set("0123456789abcdef")):
                fail("RASTER_HASH", "Raster SHA-256 must contain 64 hexadecimal digits", member=RASTERS)
            if size is not None and (type(size) is not int or size < 0):
                fail("RASTER_SIZE", "Raster size must be a nonnegative integer", member=RASTERS)
            member, _ = self._reference(item.get("archive_path"), RASTERS)
            if request not in ids:
                self._note("RASTER_ASSOCIATION_UNKNOWN", "Raster has no matching request", severity="warning", member=member)
            yield RasterAsset(member, request, sha.lower() if sha else None, size, item)

    def _check_open(self):
        if self._closed:
            fail("ARCHIVE_CLOSED", "Archive has been closed", category="lifecycle")

    def _check_supported(self):
        self._check_open()
        if not self.supported:
            fail("CONTAINER_UNSUPPORTED", "Only raw member access is supported for this version", category="unsupported")

    @property
    def manifest(self):
        return self.read_json("manifest.json")

    @property
    def members(self):
        self._check_open()
        return tuple(MemberInfo(i.filename, i.file_size, i.compress_size, i.is_dir()) for i in self._members.values())

    @property
    def datasets(self):
        """Mapping of logical dataset path to DatasetInfo, in archive order."""
        self._check_supported()
        return MappingProxyType(self._datasets)

    @property
    def rasters(self):
        self._check_supported()
        if self._raster_error is not None:
            raise self._raster_error.with_traceback(None)
        return self._rasters

    def open_member(self, name):
        self._check_open()
        info = self._members.get(name)
        if info is None or info.is_dir():
            fail("MEMBER_NOT_FOUND", "Readable member does not exist", member=name)
        try:
            stream = PayloadReader(self, info, self._zip.open(info))
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as error:
            raise USPPError("PAYLOAD_CORRUPT", "Cannot open ZIP payload", member=name) from error
        self._streams.add(stream)
        return stream

    def open_dataset(self, path):
        self._check_supported()
        if path not in self._datasets:
            fail("DATASET_NOT_FOUND", "Dataset does not exist", dataset=path)
        return self.open_member(self._datasets[path].data_file)

    def chunks(self, name, budget=None):
        budget = budget or Budget(self.limits, self.cancel)
        with self.open_member(name) as stream:
            while chunk := stream.read(min(1024**2, self.limits.max_read_bytes)):
                budget.check()
                yield chunk

    def read_member(self, name, limit=None):
        """Read a whole member, refusing one larger than limit (max_decode_bytes)."""
        self._check_open()
        info = self._members.get(name)
        if info is not None and info.file_size > (limit or self.limits.max_decode_bytes):
            fail("READ_LIMIT", "Member exceeds the read limit; read it in chunks instead", category="policy", member=name)
        return b"".join(self.chunks(name))

    def read_dataset(self, path):
        with self.open_dataset(path):
            return self.read_member(self._datasets[path].data_file)

    def read_json(self, name):
        """Read a JSON member as an immutable view; the archive's own documents are kept."""
        self._check_open()
        if name in self._documents:
            return self._documents[name]
        if name not in self._members:
            fail("MISSING_MEMBER", "Required JSON member is missing", member=name)
        try:
            value = freeze(load_json(self.read_member(name, self.limits.max_json_bytes), max_depth=self.limits.max_depth))
        except USPPError as error:
            d = error.diagnostic
            raise USPPError(d.code, d.message, category=d.category, member=name) from error
        if name in DOCUMENTS:
            self._documents[name] = value
        return value

    def digest(self, name, budget=None):
        """SHA-256 and size of a member's actual uncompressed bytes."""
        digest, size = hashlib.sha256(), 0
        for chunk in self.chunks(name, budget):
            digest.update(chunk)
            size += len(chunk)
        return digest.hexdigest(), size

    def validate(self, *, verify_payloads=False, verify_hashes=False):
        self._check_open()
        budget, found = Budget(self.limits, self.cancel), list(self._diagnostics)

        def attempt(action):
            try:
                return action()
            except USPPError as error:
                if error.diagnostic.category in ("cancelled", "policy"):
                    raise
                found.append(error.diagnostic)

        for name in ("metadata.json", "structure.json", "groups.json"):
            if self.supported and name in self._members:
                attempt(lambda: _object(self.read_json(name), name))
        names = [m.name for m in self.members if verify_payloads and not m.is_directory]
        if verify_hashes:
            names += [r.archive_path for r in self._rasters if r.archive_path in self._members]
        digests = {name: attempt(lambda: self.digest(name, budget)) for name in dict.fromkeys(names)}
        verified = 0
        for raster in self._rasters if verify_hashes else ():
            actual = digests.get(raster.archive_path)
            if actual is None:
                continue
            if raster.sha256 is None:
                found.append(Diagnostic("HASH_UNAVAILABLE", "Raster has no declared hash", severity="warning", member=raster.archive_path))
            elif (raster.sha256, actual[1] if raster.size is None else raster.size) != actual:
                found.append(Diagnostic("HASH_MISMATCH", "Raster differs from its declared hash or size", member=raster.archive_path))
            else:
                verified += 1
        return ValidationReport(tuple(found), sum(d is not None for d in digests.values()), verified)

    def extract(self, output, members=None):
        """Copy raw members to a new directory and return its path."""
        names = tuple(dict.fromkeys(self._members if members is None else members))
        targets = {}
        for name in names:
            if name not in self._members:
                fail("MEMBER_NOT_FOUND", "Selected member does not exist", member=name)
            if targets.setdefault(portable_key(name), name) != name:
                fail("PATH_COLLISION", "Members would share one extraction path", category="output", member=name)
        for key, name in targets.items():
            parts = key.split("/")
            for i in range(1, len(parts)):
                if not targets.get("/".join(parts[:i]), "/").endswith("/"):
                    fail("PATH_COLLISION", "An extraction path's parent is a file", category="output", member=name)
        with staged_directory(output) as stage:
            for name in names:
                if self._members[name].is_dir():
                    (stage / name).mkdir(parents=True, exist_ok=True)
                else:
                    self._copy(name, stage / name)
        return Path(output).absolute()

    def _copy(self, name, target):
        digest, size = hashlib.sha256(), 0
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            for chunk in self.chunks(name):
                stream.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size

    def extract_rasters(self, output, request_ids=None):
        """Copy captured rasters and an index.json that names every missing request."""
        rasters = self.rasters
        manifest = plain(self.read_json(RASTERS)) if RASTERS in self._members else {}
        requests = {r["id"]: r for r in manifest.get("requests", [])}
        wanted = set(request_ids) if request_ids is not None else None
        if wanted is not None and wanted - set(requests) - {r.request_id for r in rasters}:
            fail("REQUEST_NOT_FOUND", "Selected raster request does not exist")
        assets, copied = [], {}
        with staged_directory(output) as stage:
            for raster in rasters:
                name = raster.archive_path
                if wanted is not None and raster.request_id not in wanted or name not in self._members:
                    continue
                if name not in copied:
                    suffix = Path(name).suffix.lower()
                    suffix = suffix if suffix[1:].isalnum() and len(suffix) <= 12 else ".bin"
                    path = f"assets/{hashlib.sha256(name.encode()).hexdigest()}{suffix}"
                    copied[name] = path, *self._copy(name, stage / path)
                path, sha, size = copied[name]
                if raster.sha256 not in (None, sha) or raster.size not in (None, size):
                    fail("HASH_MISMATCH", "Captured raster differs from its declared hash or size", member=name)
                assets.append(plain(raster.metadata) | dict(output_path=path, actual_sha256=sha, actual_size=size))
            done = {a.get("request_id") for a in assets} | {
                r.get("request_id") for r in manifest.get("skipped_requests", []) if r.get("reason") == "unused_texture_set"}
            missing = [r for i, r in requests.items() if i not in done and (wanted is None or i in wanted)]
            index = dict(assets=assets, missing_requests=missing)
            (stage / "index.json").write_text(json.dumps(index, indent=2), "utf-8")
        return index

    def write(self, output, *, replace=None, compression="preserve"):
        """Write every member to a new archive, replacing or adding the given bytes.

        The result is reopened and compared byte for byte before it is published.
        """
        methods = dict(preserve=None, stored=zipfile.ZIP_STORED, deflated=zipfile.ZIP_DEFLATED)
        if compression not in methods:
            raise ValueError("compression must be preserve, stored or deflated")
        self._check_open()
        replace, budget, expected = dict(replace or {}), Budget(self.limits, self.cancel), {}
        if any(not isinstance(k, str) or not k or k.endswith("/") or not isinstance(v, bytes) for k, v in replace.items()):
            raise TypeError("replace must map member names to bytes")
        if self.validate().status == "invalid":
            fail("SOURCE_INVALID", "Cannot write a new archive from invalid source metadata")
        with staged_file(output) as (stage, stream):
            with zipfile.ZipFile(LimitedWriter(stream, budget), "w", compresslevel=1) as target:
                target.comment = self._zip.comment
                for name in dict.fromkeys([*self._members, *replace]):
                    original = self._members.get(name)
                    info = zipfile.ZipInfo(name, original.date_time if original else (1980, 1, 1, 0, 0, 0))
                    info.filename = name  # ZipInfo rewrites backslashes on Windows.
                    info.compress_type = methods[compression]
                    if original is not None:
                        info.external_attr, info.create_system = original.external_attr, original.create_system
                        info.comment = original.comment
                    if info.compress_type is None:
                        info.compress_type = original.compress_type if original else zipfile.ZIP_DEFLATED
                    if original is not None and original.is_dir():
                        target.writestr(info, b"")
                        continue
                    info.file_size = len(replace[name]) if name in replace else original.file_size
                    digest, size = hashlib.sha256(), 0
                    with target.open(info, "w", force_zip64=info.file_size >= 2**31) as member:
                        for chunk in (replace[name],) if name in replace else self.chunks(name, budget):
                            member.write(chunk)
                            digest.update(chunk)
                            size += len(chunk)
                    expected[name] = digest.hexdigest(), size
            stream.flush()
            with Archive.open(stage, limits=self.limits, cancel=self.cancel) as written:
                actual = {m.name: written.digest(m.name, budget) for m in written.members if not m.is_directory}
                if actual != expected or written.validate().status == "invalid":
                    fail("WRITE_VERIFY", "Written archive differs from the intended contents", category="output")
            self._check_unchanged()
        return Path(output).absolute()

    def _check_unchanged(self):
        """Refuse to publish output made from a file that was replaced or modified meanwhile."""
        def identity(stat):
            return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
        try:
            same = identity(self._stat) == identity(self.path.stat()) == identity(os.fstat(self._source.fileno()))
        except OSError:
            same = False
        if not same:
            fail("SOURCE_CHANGED", "Archive changed after it was opened; open it again", category="unsupported")

    def close(self):
        if not self._closed:
            for stream in tuple(self._streams):
                stream.close()
            for resource in (self._zip, self._source):
                if resource is not None:
                    resource.close()
            self._closed = True

    def __enter__(self):
        self._check_open()
        return self

    def __exit__(self, *_):
        self.close()
