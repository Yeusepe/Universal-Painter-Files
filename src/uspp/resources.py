"""Caller-selected external files; source identifiers never select host paths."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
import hashlib
import os
from pathlib import Path
import re
import stat
import time
from types import MappingProxyType
from ._documents import load_document, validate_document
from .diagnostics import USPPError, fail
from .models import freeze, plain
from .selection import ValueSelection


_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")


@dataclass(frozen=True)
class ResourcePolicy:
    max_file_bytes: int = 256 * 1024**2
    max_read_bytes: int = 1024**2
    max_milliseconds: int = 120_000

    def __post_init__(self):
        for field in fields(self):
            if type(getattr(self, field.name)) is not int or getattr(self, field.name) <= 0:
                raise ValueError(f"{field.name} must be a positive integer")


@dataclass(frozen=True)
class ResourceReference:
    id: str
    selection: ValueSelection
    evidence: str
    kind: str = "opaque"
    required: bool = True
    source: dict | None = None

    def __post_init__(self):
        if not isinstance(self.selection, ValueSelection):
            raise TypeError("resource selection must be ValueSelection")
        validate_document(self.to_dict(), "resource-bundle.schema.json#/$defs/reference")
        if self.source is not None:
            object.__setattr__(self, "source", freeze(dict(self.source, size=int(self.source["size"]))))

    def to_dict(self):
        value = dict(id=self.id, selection=self.selection.to_dict(), evidence=self.evidence,
                     kind=self.kind, required=self.required)
        if self.source is not None:
            value["source"] = plain(self.source)
        return value

    @classmethod
    def from_dict(cls, value):
        try:
            return cls(**{**value, "selection": ValueSelection.from_dict(value["selection"])})
        except (KeyError, TypeError) as exc:
            raise ValueError("invalid resource reference fields") from exc


class _Reader:
    def __init__(self, source, path, resource_id, policy, expected, limit, check):
        self.source, self.path, self.id = source, path, resource_id
        self.policy, self.expected, self.limit, self.check = policy, expected, limit, check
        self.initial = os.fstat(source.fileno())
        if not stat.S_ISREG(self.initial.st_mode):
            fail("RESOURCE_NOT_REGULAR", "Mapped resource must be a regular file", category="unsupported")
        if self.initial.st_size > limit:
            fail("RESOURCE_SIZE_LIMIT", "Mapped resource exceeds the available byte budget", category="policy")
        if expected and self.initial.st_size != expected["size"]:
            fail("RESOURCE_CHANGED", "Mapped resource size differs from the reviewed binding", category="unsupported")
        self.size, self.digest, self.verified = 0, hashlib.sha256(), False

    def read(self, size):
        try:
            return self._read(size)
        except OSError as exc:
            raise USPPError("RESOURCE_IO", "Cannot read or verify the mapped resource file", category="io") from exc

    def _read(self, size):
        if type(size) is not int or not 0 <= size <= self.policy.max_read_bytes:
            fail("RESOURCE_READ_LIMIT", "Resource reads require an explicit bounded byte count", category="policy")
        self.check()
        if self.source.closed:
            fail("RESOURCE_CLOSED", "Resource reader is closed", category="lifecycle")
        if size == 0:
            return b""
        self.verified = False
        data = self.source.read(size)
        self.check()
        if data:
            if len(data) > self.limit - self.size:
                fail("RESOURCE_SIZE_LIMIT", "Actual resource bytes exceed policy", category="policy")
            self.size += len(data)
            self.digest.update(data)
            return data
        after = os.fstat(self.source.fileno())
        if (self.initial.st_size, self.initial.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or self.size != after.st_size:
            fail("RESOURCE_CHANGED", "Mapped resource changed while being read", category="unsupported")
        current = self.path.stat()
        if not os.path.samestat(after, current) or (after.st_size, after.st_mtime_ns) != (current.st_size, current.st_mtime_ns):
            fail("RESOURCE_CHANGED", "Mapped resource path was replaced while being read", category="unsupported")
        if self.expected and (self.size != self.expected["size"] or self.digest.hexdigest() != self.expected["sha256"]):
            fail("RESOURCE_CHANGED", "Mapped resource bytes differ from the reviewed binding", category="unsupported")
        self.verified = True
        return b""

    def binding(self):
        if not self.verified:
            fail("RESOURCE_UNVERIFIED", "Read the complete resource before obtaining its binding", category="unsupported")
        return dict(id=self.id, size=self.size, sha256=self.digest.hexdigest())


class FileResourceResolver:
    """Explicit file mappings only; no URI lookup, search paths, downloads, or evaluation."""
    def __init__(self, files, *, policy=None):
        if not isinstance(files, dict):
            raise ValueError("resource file map must be an object")
        self.policy = policy if policy is not None else ResourcePolicy()
        if not isinstance(self.policy, ResourcePolicy):
            raise TypeError("policy must be ResourcePolicy")
        paths = {}
        for key, value in files.items():
            if not isinstance(key, str) or not _ID.fullmatch(key):
                raise ValueError("resource map keys must be lowercase resource identifiers")
            path = Path(value)
            if not path.is_absolute() or "\0" in str(path):
                raise ValueError("resource mappings must use explicit absolute local paths")
            paths[key] = path
        self._paths = MappingProxyType(paths)

    @classmethod
    def from_file(cls, path, *, policy=None):
        path = Path(path).resolve()
        config = load_document(path)
        validate_document(config, "resource-bundle.schema.json#/$defs/fileMap", "RESOURCE_CONFIGURATION")
        try:
            files = {}
            for key, value in config["files"].items():
                candidate = Path(value)
                files[key] = candidate if candidate.is_absolute() else path.parent / candidate
            return cls(files, policy=policy)
        except (TypeError, ValueError) as exc:
            raise USPPError("RESOURCE_CONFIGURATION", str(exc)) from exc

    def capabilities(self):
        return dict(id="uspp-file-resolver", version="1.0", policy=asdict(self.policy), evaluation="not_performed")

    @contextmanager
    def open(self, resource_id, *, expected=None, limit=None, check=None):
        path = self._paths.get(resource_id)
        if path is None:
            fail("RESOURCE_UNMAPPED", "No caller-provided file maps this resource identifier", category="missing_resource")
        if expected is not None:
            expected = plain(expected)
            validate_document(expected, "resource-bundle.schema.json#/$defs/file", "RESOURCE_BINDING_INVALID")
            if expected["id"] != resource_id:
                fail("RESOURCE_BINDING_INVALID", "Expected binding selects another resource")
        if limit is not None and (type(limit) is not int or limit < 0):
            raise ValueError("resource byte limit must be a nonnegative integer")
        limit = min(self.policy.max_file_bytes, limit) if limit is not None else self.policy.max_file_bytes
        deadline = time.monotonic() + self.policy.max_milliseconds / 1000
        def checked():
            if check:
                check()
            if time.monotonic() >= deadline:
                fail("RESOURCE_TIMEOUT", "External resource read exceeded its deadline", category="policy")
        checked()
        source, descriptor = None, None
        try:
            try:
                if not stat.S_ISREG(path.stat().st_mode):
                    fail("RESOURCE_NOT_REGULAR", "Mapped resource must be a regular file", category="unsupported")
                # Nonblocking open prevents a replaced POSIX FIFO from blocking before fstat.
                flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                descriptor = os.open(path, flags)
                source = os.fdopen(descriptor, "rb", closefd=False)
                reader = _Reader(source, path, resource_id, self.policy, expected, limit, checked)
            except FileNotFoundError as exc:
                raise USPPError("RESOURCE_MISSING", "Caller-mapped resource file does not exist", category="missing_resource") from exc
            except OSError as exc:
                raise USPPError("RESOURCE_IO", "Cannot open the caller-mapped resource file", category="io") from exc
            yield reader
        finally:
            try:
                if source is not None:
                    source.close()
            finally:
                if descriptor is not None:
                    os.close(descriptor)

    def inspect(self, resource_id, *, limit=None, check=None):
        with self.open(resource_id, limit=limit, check=check) as resource:
            while resource.read(self.policy.max_read_bytes):
                pass
            return resource.binding()
