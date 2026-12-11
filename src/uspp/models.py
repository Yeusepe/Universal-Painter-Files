"""Shared records, operation limits and immutable metadata views."""
from dataclasses import dataclass, fields
from functools import cached_property
from types import MappingProxyType
from collections.abc import Mapping
import base64
import hashlib
import time
from .diagnostics import Diagnostic, fail


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze(v) for v in value)
    return value


def plain(value):
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def _binary_view(value, *, dataset, member, digest, embed_binary, max_embed_bytes, check=None):
    if type(max_embed_bytes) is not int or max_embed_bytes < 0:
        raise ValueError("max_embed_bytes must be a nonnegative integer")
    embedded = 0

    def view(item, parent=None, key=None):
        nonlocal embedded
        if check:
            check()
        if isinstance(item, Mapping):
            return {k: view(v, item, k) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [view(v) for v in item]
        if isinstance(item, bytes):
            offset = parent.get(f"{key}_offset", parent.get("offset")) if parent is not None else None
            if offset is None:
                fail("BINARY_LOCATION", "Decoded binary value has no source location")
            if embed_binary:
                embedded += len(item)
                if embedded > max_embed_bytes:
                    fail("EMBED_LIMIT", "Embedded binary values exceed policy", category="policy", dataset=dataset, member=member)
                return {"$binary": dict(encoding="base64", data=base64.b64encode(item).decode("ascii"), length=len(item), offset=offset)}
            return {"$binary": dict(encoding="source-range", member=member, source_sha256=digest,
                                    offset=offset, length=len(item))}
        return item

    result = view(value)
    return result, embedded


@dataclass(frozen=True)
class ArchivePolicy:
    max_archive_bytes: int = 64 * 1024**3
    max_directory_bytes: int = 16 * 1024**2
    max_entries: int = 100_000
    max_member_bytes: int = 8 * 1024**3
    max_total_bytes: int = 32 * 1024**3
    max_read_bytes: int = 64 * 1024**2
    max_json_bytes: int = 16 * 1024**2
    max_json_depth: int = 64
    max_export_bytes: int = 64 * 1024**2

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field.name} must be a positive integer")


@dataclass(frozen=True)
class ExportPolicy:
    max_images: int = 1024
    max_image_bytes: int = 256 * 1024**2
    max_total_image_bytes: int = 256 * 1024**2
    max_image_pixels: int = 16_777_216
    max_output_bytes: int = 272 * 1024**2
    max_milliseconds: int = 120_000

    def __post_init__(self):
        for f in fields(self):
            if type(getattr(self, f.name)) is not int or getattr(self, f.name) <= 0:
                raise ValueError(f"{f.name} must be a positive integer")


class ExportBudget:
    def __init__(self, policy, cancel):
        self.deadline = time.monotonic() + policy.max_milliseconds / 1000
        self.cancel = cancel

    def check(self):
        if self.cancel is not None and self.cancel.is_set():
            fail("CANCELLED", "Semantic export cancelled", category="cancelled")
        if time.monotonic() >= self.deadline:
            fail("EXPORT_TIMEOUT", "Semantic export deadline exceeded", category="policy")


@dataclass(frozen=True)
class MemberInfo:
    name: str
    size: int
    compressed_size: int
    is_directory: bool

    def to_dict(self):
        return dict(name=self.name, size=self.size, compressed_size=self.compressed_size,
                    is_directory=self.is_directory)


@dataclass(frozen=True)
class DatasetInfo:
    path: str
    data_file: str | None
    size: int | None
    metadata: Mapping

    def to_dict(self):
        return dict(path=self.path, data_file=self.data_file, size=self.size,
                    metadata=plain(self.metadata))


@dataclass(frozen=True)
class RasterAsset:
    archive_path: str | None
    request_id: str | None
    sha256: str | None
    size: int | None
    metadata: Mapping

    def to_dict(self):
        return plain(self.metadata)


@dataclass(frozen=True)
class DecodePolicy:
    """Limits shared across a single decode or an entire archive stream scan."""
    max_bytes: int = 64 * 1024**2
    max_depth: int = 64
    max_nodes: int = 100_000
    max_items: int = 100_000
    max_string_bytes: int = 16 * 1024**2
    max_types: int = 20_000
    max_milliseconds: int = 5_000

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field.name} must be a positive integer")
        # Recursive parsing and JSON views need headroom under Python's stack limit.
        if self.max_depth > 128:
            raise ValueError("max_depth cannot exceed 128")


@dataclass(frozen=True)
class DecodedStream:
    dataset: str | None
    member: str | None
    encoding: str | None
    data_version: int | None
    status: str
    tree: Mapping | None
    diagnostics: tuple[Diagnostic, ...]
    raw: bytes | None
    source_size: int | None
    registry: tuple = ()
    nodes: int = 0

    @cached_property
    def source_sha256(self):
        return hashlib.sha256(self.raw).hexdigest() if self.raw is not None and self.status != "limited" else None

    def select(self, path=()):
        """Select a native field/item path without flattening duplicate fields."""
        from .selection import select_value
        return select_value(self, path)

    def to_dict(self, *, embed_binary=False, max_embed_bytes=1024**2):
        """Binary values default to exact source ranges, never lossy text conversion."""
        digest = self.source_sha256
        values, embedded = _binary_view(dict(tree=self.tree, registry=self.registry), dataset=self.dataset,
            member=self.member, digest=digest, embed_binary=embed_binary, max_embed_bytes=max_embed_bytes)
        result = dict(schema_version="1.0", kind="uspp-decoded-stream", dataset=self.dataset,
                      member=self.member, encoding=self.encoding, data_version=self.data_version,
                      status=self.status, tree=values["tree"], registry=values["registry"],
                      raw_source=dict(member=self.member, sha256=digest, size=self.source_size),
                      nodes=self.nodes, inspection_only=True,
                      diagnostics=[d.to_dict() for d in self.diagnostics])
        result["embedded_bytes"] = embedded
        return result
