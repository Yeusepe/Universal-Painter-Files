"""Lazy, read-only access to USPP containers without Painter or HDF5 imports."""
import hashlib
import os
from pathlib import Path
import zipfile
import zlib
from collections.abc import Mapping
from ._zip import PayloadReader, check_members, preflight
from ._documents import loads
from .diagnostics import Diagnostic, USPPError, fail
from .models import ArchivePolicy, DatasetInfo, DecodePolicy, DecodedStream, MemberInfo, RasterAsset, freeze
from .validation import ValidationReport


_METADATA_MEMBERS = frozenset(("manifest.json", "datasets.json", "metadata.json",
                               "structure.json", "groups.json", "raster/manifest.json"))


def _object(value, member):
    if not isinstance(value, Mapping):
        fail("JSON_SHAPE", "Expected a JSON object", member=member)
    return value


class Archive:
    """Use Archive.open() in a with block. Independent handles may be used concurrently.

    An individual handle and its readers are single-threaded. Reads are bounded
    individually; repeated access does not deplete the archive handle.
    """
    def __init__(self):
        raise TypeError("Use Archive.open(path, policy=...)")

    @classmethod
    def open(cls, path, *, policy=None):
        self = object.__new__(cls)
        self.policy = policy if policy is not None else ArchivePolicy()
        if not isinstance(self.policy, ArchivePolicy):
            raise TypeError("policy must be an ArchivePolicy")
        self.path = Path(path).resolve()
        self._closed = False
        self._streams = set()
        self._cache = {}
        self._resource_inspection = None
        self._source_binding = None
        self._diagnostics = []
        self._source = None
        self._zip = None
        self._datasets = ()
        self._rasters = ()
        self._raster_supported = True
        self._raster_error = None
        try:
            self._source = self.path.open("rb")
            self._opened_stat = os.fstat(self._source.fileno())
            preflight(self._source, self.policy)
            self._zip = zipfile.ZipFile(self._source, "r")
            self._members = check_members(self._zip, self.policy)
            self._manifest = freeze(_object(self._json("manifest.json"), "manifest.json"))
            version = self._manifest.get("format_version")
            self.container_supported = (type(version) is int and version == 2) or (
                "format_version" not in self._manifest and self._manifest.get("version") == "1.0")
            if not self.container_supported:
                self._diagnostics.append(Diagnostic("CONTAINER_UNSUPPORTED", "Container version is not supported; raw members remain readable",
                                                    category="unsupported", member="manifest.json"))
            else:
                self._load_datasets()
                try:
                    self._load_rasters()
                except USPPError as exc:
                    if exc.diagnostic.category == "cancelled":
                        raise
                    self._raster_supported = False
                    self._raster_error = exc.with_traceback(None)
                    self._diagnostics.append(exc.diagnostic)
            return self
        except (zipfile.BadZipFile, EOFError, UnicodeError, zlib.error) as exc:
            self.close()
            raise USPPError("INVALID_ZIP", "Archive ZIP structure is invalid") from exc
        except BaseException:
            self.close()
            raise

    def _ensure_open(self):
        if self._closed:
            fail("ARCHIVE_CLOSED", "Archive has been closed", category="lifecycle")

    def _ensure_unedited(self):
        """Legacy native-only evaluators must not silently ignore SDK authoring."""
        self._ensure_open()
        if self.manifest.get("authored_document") is not None:
            fail("AUTHORED_EDITS_UNSUPPORTED", "This operation reads original native values and cannot apply authored SDK edits; use the Project model", category="unsupported")

    def _ensure_supported(self):
        self._ensure_open()
        if not self.container_supported:
            fail("CONTAINER_UNSUPPORTED", "Only raw member access is supported for this version", category="unsupported")

    @property
    def manifest(self):
        self._ensure_open()
        return self._manifest

    @property
    def capabilities(self):
        self._ensure_open()
        base = ("member_inventory", "raw_member_reads", "raw_extraction")
        if not self.container_supported:
            return base
        return base + ("dataset_reads", "inspection_json", "hbo_inspection") + (("raster_extraction",) if self._raster_supported else ())

    def _json(self, member, *, optional=False):
        if member in self._cache:
            return self._cache[member]
        if member not in self._members:
            if optional:
                return None
            fail("MISSING_MEMBER", "Required JSON member is missing", member=member)
        info = self._members[member]
        if info.file_size > self.policy.max_json_bytes:
            fail("JSON_SIZE", "JSON document exceeds policy", category="policy", member=member)
        try:
            with self.open_member(member) as stream:
                chunks = []
                total = 0
                while chunk := stream.read(min(65536, self.policy.max_read_bytes)):
                    total += len(chunk)
                    if total > self.policy.max_json_bytes:
                        fail("JSON_SIZE", "JSON document exceeds policy", category="policy", member=member)
                    chunks.append(chunk)
            value = loads(b"".join(chunks), max_depth=self.policy.max_json_depth, member=member)
        except (UnicodeError, ValueError, RecursionError) as exc:
            raise USPPError("INVALID_JSON", "Malformed UTF-8 JSON document", member=member) from exc
        value = freeze(value)
        if member in _METADATA_MEMBERS:
            self._cache[member] = value
        return value

    def _reference(self, value, member, *, dataset=None):
        if not isinstance(value, str) or not value:
            self._diagnostics.append(Diagnostic("MISSING_PAYLOAD_REFERENCE", "Payload reference is absent or invalid", member=member, dataset=dataset))
            return None
        info = self._members.get(value)
        if info is None or info.is_dir():
            self._diagnostics.append(Diagnostic("MISSING_PAYLOAD", "Referenced payload is missing", member=value, dataset=dataset))
        return value

    def _load_datasets(self):
        raw = _object(self._json("datasets.json"), "datasets.json")
        datasets = []
        for path, value in raw.items():
            value = _object(value, "datasets.json")
            if "path" in value and value["path"] != path:
                self._diagnostics.append(Diagnostic("DATASET_PATH_MISMATCH", "Dataset key and declared path disagree", member="datasets.json", dataset=path))
            ref = self._reference(value.get("data_file"), "datasets.json", dataset=path)
            info = self._members.get(ref)
            declared_size = value.get("size")
            if declared_size is not None and (type(declared_size) is not int or declared_size < 0):
                fail("DATASET_SIZE", "Dataset size must be a nonnegative integer", member="datasets.json", dataset=path)
            if info and declared_size is not None and declared_size != info.file_size:
                self._diagnostics.append(Diagnostic("DATASET_SIZE_MISMATCH", "Dataset and ZIP payload sizes disagree", member=ref, dataset=path))
            datasets.append(DatasetInfo(path, ref, info.file_size if info and not info.is_dir() else None, freeze(value)))
        self._datasets = tuple(datasets)
        self._dataset_map = {ds.path: ds for ds in datasets}

    def _load_rasters(self):
        raw = self._json("raster/manifest.json", optional=True)
        if raw is None:
            return
        raw = _object(raw, "raster/manifest.json")
        if raw.get("version") != 1 or type(raw.get("version")) is not int:
            self._raster_supported = False
            self._diagnostics.append(Diagnostic("RASTER_VERSION_UNSUPPORTED", "Raster manifest version is unsupported", category="unsupported", member="raster/manifest.json"))
            return
        for key in ("requests", "assets", "skipped_requests", "warnings"):
            if key in raw and not isinstance(raw[key], (list, tuple)):
                fail("JSON_SHAPE", f"Raster {key} must be an array", member="raster/manifest.json")
        ids = set()
        for request in raw.get("requests", []):
            _object(request, "raster/manifest.json")
            rid = request.get("id")
            if not isinstance(rid, str) or not rid or rid in ids:
                fail("RASTER_REQUEST_ID", "Raster request IDs must be nonempty and unique", member="raster/manifest.json")
            ids.add(rid)
        assets = []
        for item in raw.get("assets", []):
            _object(item, "raster/manifest.json")
            ref = self._reference(item.get("archive_path"), "raster/manifest.json")
            sha, size, rid = item.get("sha256"), item.get("size"), item.get("request_id")
            if sha is not None and (not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in sha)):
                fail("RASTER_HASH", "Raster SHA-256 must contain 64 hexadecimal digits", member="raster/manifest.json")
            if size is not None and (type(size) is not int or size < 0):
                fail("RASTER_SIZE", "Raster size must be a nonnegative integer", member="raster/manifest.json")
            if rid is not None and not isinstance(rid, str):
                fail("RASTER_REQUEST_ID", "Raster asset request ID must be a string", member="raster/manifest.json")
            if rid not in ids:
                self._diagnostics.append(Diagnostic("RASTER_ASSOCIATION_UNKNOWN", "Asset has no matching request metadata", severity="warning", category="missing_optional", member=ref))
            assets.append(RasterAsset(ref, rid, sha.lower() if sha else None, size, freeze(item)))
        self._rasters = tuple(assets)

    def iter_members(self):
        self._ensure_open()
        return iter(tuple(MemberInfo(i.filename, i.file_size, i.compress_size, i.is_dir())
                          for i in self._members.values()))

    def iter_datasets(self):
        self._ensure_supported()
        return iter(self._datasets)

    def iter_rasters(self):
        self._ensure_supported()
        if self._raster_error is not None:
            raise self._raster_error.with_traceback(None)
        if not self._raster_supported:
            fail("RASTER_VERSION_UNSUPPORTED", "Raster manifest version is unsupported", category="unsupported", member="raster/manifest.json")
        return iter(self._rasters)

    def open_member(self, name):
        self._ensure_open()
        info = self._members.get(name)
        if info is None or info.is_dir():
            fail("MEMBER_NOT_FOUND", "Readable member does not exist", member=name)
        try:
            stream = PayloadReader(self, info, self._zip.open(info, "r"))
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
            raise USPPError("PAYLOAD_CORRUPT", "Cannot open ZIP payload", member=name) from exc
        self._streams.add(stream)
        return stream

    def open_dataset(self, path):
        self._ensure_supported()
        ds = self._dataset_map.get(path)
        if ds is None:
            fail("DATASET_NOT_FOUND", "Dataset does not exist", dataset=path)
        if ds.data_file is None:
            fail("MISSING_PAYLOAD_REFERENCE", "Dataset has no payload reference", dataset=path)
        return self.open_member(ds.data_file)

    def read_dataset(self, path):
        with self.open_dataset(path) as stream:
            return stream.read()

    def _decode_dataset(self, dataset, budget, visitor=None):
        from .codecs.hbo import MAGIC, decode_hbo
        encoding, data_version = None, None
        try:
            budget.check()
            with self.open_dataset(dataset.path) as stream:
                prefix = b""
                while len(prefix) < 12:
                    budget.check()
                    chunk = stream.read(min(12 - len(prefix), self.policy.max_read_bytes))
                    if not chunk:
                        break
                    prefix += chunk
                budget.claim_bytes(len(prefix))
                if len(prefix) < 4 or int.from_bytes(prefix[:4], "little") != MAGIC:
                    if dataset.metadata.get("is_hbo") is True:
                        fail("HBO_BAD_MAGIC", "Dataset is marked HBO but has no HBO magic", offset=0)
                    return DecodedStream(dataset.path, dataset.data_file, None, None, "not_hbo", None,
                                         (), None, dataset.size)
                if len(prefix) >= 12:
                    encoding = {0: "inline", 1: "registry"}.get(int.from_bytes(prefix[4:8], "little"))
                    data_version = int.from_bytes(prefix[8:12], "little")
                budget.claim_bytes(dataset.size - len(prefix))
                chunks = [prefix]
                while chunk := stream.read(min(1024**2, self.policy.max_read_bytes)):
                    budget.check()
                    chunks.append(chunk)
                raw = b"".join(chunks)
            return decode_hbo(raw, dataset=dataset.path, member=dataset.data_file,
                              policy=budget.policy, _budget=budget, _claimed=True, _visitor=visitor)
        except USPPError as exc:
            d = exc.diagnostic
            if d.category == "cancelled":
                raise
            diagnostic = Diagnostic(d.code, d.message, category=d.category, member=dataset.data_file,
                                    dataset=dataset.path, offset=d.offset)
            status = {"unsupported": "unsupported", "policy": "limited"}.get(d.category, "invalid")
            return DecodedStream(dataset.path, dataset.data_file, encoding, data_version, status, None,
                                 (diagnostic,), None, dataset.size)

    def decode_dataset(self, path, *, policy=None, cancel=None):
        """Inspect one dataset. The raw member remains available for every result."""
        from .codecs.hbo import DecodeBudget
        self._ensure_supported()
        dataset = self._dataset_map.get(path)
        if dataset is None:
            fail("DATASET_NOT_FOUND", "Dataset does not exist", dataset=path)
        policy = policy if policy is not None else DecodePolicy()
        if not isinstance(policy, DecodePolicy):
            raise TypeError("policy must be a DecodePolicy")
        return self._decode_dataset(dataset, DecodeBudget(policy, cancel))

    def visit_dataset(self, path, visitor, *, policy=None, cancel=None):
        """Visit every HBO value; the visitor's result replaces children in parents."""
        from .codecs.hbo import DecodeBudget
        self._ensure_supported()
        dataset = self._dataset_map.get(path)
        if dataset is None:
            fail("DATASET_NOT_FOUND", "Dataset does not exist", dataset=path)
        policy = policy if policy is not None else DecodePolicy()
        if not isinstance(policy, DecodePolicy):
            raise TypeError("policy must be a DecodePolicy")
        return self._decode_dataset(dataset, DecodeBudget(policy, cancel), visitor)

    def select_value(self, dataset, path=(), *, policy=None, cancel=None):
        """Select one native field/item value; raw bytes remain authoritative."""
        from .codecs.hbo import DecodeBudget
        from .selection import select_value
        policy = policy if policy is not None else DecodePolicy()
        if not isinstance(policy, DecodePolicy):
            raise TypeError("policy must be a DecodePolicy")
        budget = DecodeBudget(policy, cancel)
        budget.check()
        return select_value(self.decode_dataset(dataset, policy=policy, cancel=cancel), path, _check=budget.check)

    def iter_decoded(self, *, dataset_paths=None, policy=None, cancel=None):
        """Yield results including not_hbo, with one shared scan resource budget.

        If a shared limit is exhausted, the scan stops after a limited result.
        Callers must compare attempted datasets with their requested inventory.
        """
        from .codecs.hbo import DecodeBudget
        self._ensure_supported()
        policy = policy if policy is not None else DecodePolicy()
        if not isinstance(policy, DecodePolicy):
            raise TypeError("policy must be a DecodePolicy")
        paths = tuple(dataset_paths) if dataset_paths is not None else tuple(self._dataset_map)
        if len(paths) != len(set(paths)):
            fail("DUPLICATE_SELECTION", "Dataset selection contains duplicates")
        for path in paths:
            if path not in self._dataset_map:
                fail("DATASET_NOT_FOUND", "Selected dataset does not exist", dataset=path)
        budget = DecodeBudget(policy, cancel)
        for path in paths:
            result = self._decode_dataset(self._dataset_map[path], budget)
            yield result
            if result.status == "limited" and (
                    budget.nodes >= policy.max_nodes or budget.bytes >= policy.max_bytes
                    or any(d.code == "HBO_TIME_LIMIT" for d in result.diagnostics)):
                break

    def read_json(self, member):
        """Read a bounded UTF-8 JSON member as an immutable view."""
        self._ensure_open()
        return self._json(member)

    def _fingerprint(self, check):
        """Hash an immutable archive once; refuse changed/replaced files on reuse."""
        check()
        opened = self._opened_stat
        try:
            observed = (os.fstat(self._source.fileno()), self.path.stat())
        except OSError:
            fail("SOURCE_CHANGED", "Archive path is no longer available", category="unsupported")
        for current in observed:
            if (not os.path.samestat(opened, current)
                    or (opened.st_size, opened.st_mtime_ns)
                    != (current.st_size, current.st_mtime_ns)):
                fail("SOURCE_CHANGED", "Archive changed after this handle was opened; open a fresh handle", category="unsupported")
        # Windows stat and fstat can expose different ctime meanings; compare like APIs.
        if opened.st_ctime_ns != observed[0].st_ctime_ns:
            fail("SOURCE_CHANGED", "Archive changed after this handle was opened; open a fresh handle", category="unsupported")
        if self._source_binding is not None:
            return dict(self._source_binding)
        digest, size = hashlib.sha256(), 0
        with self.path.open("rb") as source:
            current = os.fstat(source.fileno())
            if not os.path.samestat(opened, current):
                fail("SOURCE_CHANGED", "Archive path no longer identifies the opened source", category="unsupported")
            if current.st_size > self.policy.max_archive_bytes:
                fail("ARCHIVE_SIZE", "Source archive exceeds policy", category="policy")
            while chunk := source.read(1024**2):
                check()
                size += len(chunk)
                if size > self.policy.max_archive_bytes:
                    fail("ARCHIVE_SIZE", "Source archive exceeds policy", category="policy")
                digest.update(chunk)
            after = os.fstat(source.fileno())
        if ((opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns)
                != (after.st_size, after.st_mtime_ns, after.st_ctime_ns) or size != opened.st_size):
            fail("SOURCE_CHANGED", "Archive changed while its content was being hashed", category="unsupported")
        self._source_binding = dict(sha256=digest.hexdigest(), size=size)
        return dict(self._source_binding)

    def _digest(self, name, *, _check=None):
        digest = hashlib.sha256()
        size = 0
        with self.open_member(name) as stream:
            while chunk := stream.read(min(1024**2, self.policy.max_read_bytes)):
                if _check:
                    _check()
                digest.update(chunk)
                size += len(chunk)
        return digest.hexdigest(), size

    def validate(self, *, verify_payloads=False, verify_hashes=False, _check=None):
        self._ensure_open()
        if _check:
            _check()
        if self._raster_error is not None and self._raster_error.diagnostic.category == "policy":
            raise self._raster_error.with_traceback(None)
        diagnostics = list(self._diagnostics)
        if self.container_supported:
            for name in ("metadata.json", "groups.json", "structure.json"):
                if _check:
                    _check()
                if name in self._members:
                    try:
                        _object(self._json(name), name)
                    except USPPError as exc:
                        if exc.diagnostic.category in ("cancelled", "policy"):
                            raise
                        diagnostics.append(exc.diagnostic)
        verified_members, verified_hashes = 0, 0
        digests = {}
        names = [i.name for i in self.iter_members() if not i.is_directory] if verify_payloads else []
        if verify_hashes:
            names += [a.archive_path for a in self._rasters if a.archive_path in self._members]
        for name in dict.fromkeys(names):
            try:
                digests[name] = self._digest(name, _check=_check)
                verified_members += 1
            except USPPError as exc:
                if exc.diagnostic.category in ("cancelled", "policy"):
                    raise
                diagnostics.append(exc.diagnostic)
        if verify_hashes:
            for asset in self._rasters:
                if _check:
                    _check()
                if asset.archive_path not in digests:
                    continue
                sha, size = digests[asset.archive_path]
                if asset.size is not None and asset.size != size:
                    diagnostics.append(Diagnostic("RASTER_SIZE_MISMATCH", "Raster differs from its declared size", member=asset.archive_path))
                if asset.sha256 is None:
                    diagnostics.append(Diagnostic("HASH_UNAVAILABLE", "Raster has no declared hash; integrity remains unverified", severity="warning", category="missing_optional", member=asset.archive_path))
                elif asset.sha256 != sha:
                    diagnostics.append(Diagnostic("HASH_MISMATCH", "Raster SHA-256 does not match", member=asset.archive_path))
                else:
                    verified_hashes += 1
        checked = ("inventory", "references")
        if verify_payloads:
            checked += ("payload_crc",)
        if verify_hashes:
            checked += ("raster_hashes",)
        return ValidationReport(tuple(diagnostics), checked, verified_members, verified_hashes)

    def close(self):
        if not self._closed:
            self._resource_inspection = None
            for stream in tuple(self._streams):
                stream.close()
            if self._zip is not None:
                self._zip.close()
            if self._source is not None:
                self._source.close()
            self._closed = True

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, *_):
        self.close()
