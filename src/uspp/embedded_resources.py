"""Bounded resources.toc inspection and source-bound native-resource byte access."""
import base64
from collections import Counter
from dataclasses import asdict, dataclass
from functools import cached_property
import hashlib
import io
import re
from .codecs.hbo import DecodeBudget
from .models import ExportBudget, ExportPolicy, DecodePolicy, freeze, plain
from ._documents import canonical
from .diagnostics import Diagnostic, USPPError, fail
from .exporters import _write_json, staged_file, staged_file_path




@dataclass(frozen=True)
class _String:
    raw: bytes
    offset: int

    @cached_property
    def text(self):
        try:
            return self.raw.decode("utf-16-be")
        except UnicodeError:
            return None

    def view(self, toc, include_values):
        value = dict(member=toc["member"], source_sha256=toc["sha256"], offset=self.offset,
                     length=len(self.raw), charset="utf-16-be")
        if include_values:
            value.update(encoding="base64", data=base64.b64encode(self.raw).decode("ascii"))
        return value


def _parse_toc(raw, budget):
    """The ordered count/QString/QStringList layout emitted by raster_resources."""
    position, groups = 0, []

    def uint():
        nonlocal position
        budget.check()
        if len(raw) - position < 4:
            fail("RESOURCE_TOC_TRUNCATED", "Resource table integer exceeds its source", offset=position)
        value = int.from_bytes(raw[position:position + 4], "big")
        position += 4
        return value

    def count():
        value = uint()
        if value > budget.policy.max_items:
            fail("RESOURCE_TOC_COUNT_LIMIT", "Resource table count exceeds policy", category="policy", offset=position - 4)
        return value

    def string():
        nonlocal position
        budget.claim_node(0)
        length = uint()
        if length in (0xfffffffe, 0xffffffff):
            fail("RESOURCE_TOC_STRING_UNSUPPORTED", "Null or extended resource table strings remain opaque", category="unsupported", offset=position - 4)
        if length > budget.policy.max_string_bytes:
            fail("RESOURCE_TOC_STRING_LIMIT", "Resource table string exceeds policy", category="policy", offset=position - 4)
        if length > len(raw) - position:
            fail("RESOURCE_TOC_TRUNCATED", "Resource table string exceeds its source", offset=position)
        result = _String(raw[position:position + length], position)
        position += length
        return result

    # The existing engine reader also accepts an empty legacy table.
    if raw:
        for _ in range(count()):
            budget.claim_node(0)
            offset = position
            resource_type = string()
            urls = tuple(string() for _ in range(count()))
            groups.append((offset, resource_type, urls))
    budget.check()
    if position != len(raw):
        fail("RESOURCE_TOC_TRAILING", "Resource table has an unsupported trailing layout", category="unsupported", offset=position)
    return tuple(groups)


def _dataset_reference(archive, path):
    dataset = archive._dataset_map.get(path)
    member = dataset.data_file if dataset else None
    info = archive._members.get(member)
    return dict(dataset=path, member=member, size=info.file_size if info else None,
                present=bool(info is not None and not info.is_dir()))


class _ResourceReader(io.RawIOBase):
    def __init__(self, archive, reference, source, policy, cancel):
        super().__init__()
        self.archive, self.reference, self.source = archive, reference, source
        self.policy, self.budget = policy, ExportBudget(policy, cancel)
        self.size, self.digest, self.verified = 0, hashlib.sha256(), False
        self.reader = None
        if archive._fingerprint(self.budget.check) != plain(source):
            fail("RESOURCE_SOURCE_MISMATCH", "Embedded resource belongs to different archive bytes", category="unsupported")
        if reference["size"] > policy.max_output_bytes:
            fail("EMBEDDED_RESOURCE_LIMIT", "Native resource exceeds output policy", category="policy")
        self.reader = archive.open_dataset(reference["dataset"])

    def readable(self):
        return True

    def read(self, size):
        self._checkClosed()
        self.archive._ensure_open()
        self.budget.check()
        if type(size) is not int or size < 0 or size > self.archive.policy.max_read_bytes:
            fail("RESOURCE_READ_LIMIT", "Embedded resource reads need an explicit bounded byte count", category="policy")
        if size == 0:
            return b""
        self.verified = False
        data = self.reader.read(min(size, self.policy.max_output_bytes - self.size + 1))
        self.budget.check()
        self.size += len(data)
        if self.size > self.policy.max_output_bytes:
            fail("EMBEDDED_RESOURCE_LIMIT", "Actual native resource bytes exceed output policy", category="policy")
        self.digest.update(data)
        if not data:
            if self.size != self.reference["size"]:
                fail("EMBEDDED_RESOURCE_SIZE", "Native resource differs from its indexed member size")
            if self.archive._fingerprint(self.budget.check) != plain(self.source):
                fail("SOURCE_CHANGED", "Archive changed during embedded resource reading", category="unsupported")
            self.verified = True
        return data

    def readinto(self, buffer):
        data = self.read(len(buffer))
        buffer[:len(data)] = data
        return len(data)

    def binding(self):
        if not self.verified:
            fail("RESOURCE_UNVERIFIED", "Read through EOF to verify the native resource", category="unsupported")
        return dict(dataset=self.reference["dataset"], member=self.reference["member"], size=self.size,
                    sha256=self.digest.hexdigest())

    def close(self):
        if self.reader is not None:
            self.reader.close()
        super().close()


@dataclass(frozen=True)
class EmbeddedResource:
    id: str
    group_index: int
    url_index: int
    resource_type: _String
    identifier: _String
    source: dict
    toc: dict
    status: str
    payload: dict | None
    metadata: dict | None

    def __post_init__(self):
        for name in ("source", "toc", "payload", "metadata"):
            object.__setattr__(self, name, freeze(plain(getattr(self, name))))

    @property
    def type_name(self):
        return self.resource_type.text

    @property
    def identifier_text(self):
        return self.identifier.text

    def to_dict(self, *, include_values=False):
        return dict(id=self.id, group_index=self.group_index, url_index=self.url_index, status=self.status,
            known_type="Alg::ResourceImage" if self.type_name == "Alg::ResourceImage" else None,
            resource_type=self.resource_type.view(self.toc, include_values), identifier=self.identifier.view(self.toc, include_values),
            payload=plain(self.payload), metadata=plain(self.metadata), integrity="unverified_until_read",
            association="image_version_token_to_logical_dataset" if self.payload is not None else "unresolved")

    def _open(self, archive, part, policy, cancel):
        archive._ensure_supported()
        if self.status in ("ambiguous", "unresolved"):
            fail("EMBEDDED_RESOURCE_UNRESOLVED", "Resource association is ambiguous or unsupported", category="unsupported")
        reference = getattr(self, part)
        if reference is None or not reference["present"]:
            fail("EMBEDDED_RESOURCE_MISSING", "Selected native resource part is absent", category="missing_resource")
        policy = policy if policy is not None else ExportPolicy()
        if not isinstance(policy, ExportPolicy):
            raise TypeError("export_policy must be ExportPolicy")
        return _ResourceReader(archive, reference, self.source, policy, cancel)

    def open_payload(self, archive, *, export_policy=None, cancel=None):
        return self._open(archive, "payload", export_policy, cancel)

    def open_metadata(self, archive, *, export_policy=None, cancel=None):
        return self._open(archive, "metadata", export_policy, cancel)


@dataclass(frozen=True)
class EmbeddedResources:
    source: dict
    entries: tuple[EmbeddedResource, ...]
    groups: tuple
    details: dict
    max_output_bytes: int

    def __post_init__(self):
        object.__setattr__(self, "source", freeze(plain(self.source)))
        object.__setattr__(self, "entries", tuple(self.entries))
        object.__setattr__(self, "groups", tuple(self.groups))
        object.__setattr__(self, "details", freeze(plain(self.details)))

    def get(self, resource_id):
        for entry in self.entries:
            if entry.id == resource_id:
                return entry
        fail("EMBEDDED_RESOURCE_NOT_FOUND", "Resource ID is not in this source-bound inventory")

    def match(self, candidate):
        from .resource_discovery import ResourceCandidate
        if not isinstance(candidate, ResourceCandidate):
            raise TypeError("candidate must be ResourceCandidate")
        if plain(candidate.source) != plain(self.source):
            fail("RESOURCE_SOURCE_MISMATCH", "Native candidate and resource inventory identify different archives", category="unsupported")
        if not candidate.usable:
            fail("RESOURCE_CANDIDATE_UNRESOLVED", "Native candidate is not uniquely usable", category="unsupported")
        value = candidate.identifier_text
        return tuple(entry for entry in self.entries if value is not None and entry.identifier_text == value)

    def to_dict(self, *, include_values=False, max_embed_bytes=1024**2, _check=lambda: None):
        if type(include_values) is not bool or type(max_embed_bytes) is not int or max_embed_bytes < 0:
            raise ValueError("include_values must be boolean and max_embed_bytes nonnegative")
        embedded = 0
        if include_values:
            for _, resource_type, _ in self.groups:
                _check()
                embedded += len(resource_type.raw)
                if embedded > max_embed_bytes:
                    fail("EMBED_LIMIT", "Resource table values exceed embedding policy", category="policy")
            for entry in self.entries:
                _check()
                embedded += len(entry.resource_type.raw) + len(entry.identifier.raw)
                if embedded > max_embed_bytes:
                    fail("EMBED_LIMIT", "Resource table values exceed embedding policy", category="policy")
        toc = self.details["toc"]
        groups = []
        for index, (offset, resource_type, urls) in enumerate(self.groups):
            _check()
            groups.append(dict(index=index, offset=offset, resource_type=resource_type.view(toc, include_values), url_count=len(urls)))
        entries = []
        for entry in self.entries:
            _check()
            entries.append(entry.to_dict(include_values=include_values))
        result = dict(schema_version="1.0", kind="uspp-embedded-resources", source=plain(self.source),
            entries=entries, groups=groups,
            binary_data="embedded_values" if include_values else "source_references", embedded_bytes=embedded, **plain(self.details))
        return result


def inspect_embedded_resources(archive, *, policy=None, export_policy=None, cancel=None):
    archive._ensure_supported()
    policy = policy if policy is not None else DecodePolicy()
    export_policy = export_policy if export_policy is not None else ExportPolicy()
    if not isinstance(policy, DecodePolicy) or not isinstance(export_policy, ExportPolicy):
        raise TypeError("policies must be DecodePolicy and ExportPolicy")
    budget = ExportBudget(export_policy, cancel)
    class Checkpoint:
        def is_set(self):
            budget.check()
            return False
    decode = DecodeBudget(policy, Checkpoint())
    source = archive._fingerprint(budget.check)
    diagnostics = list(archive.validate(_check=budget.check).diagnostics)
    reference = _dataset_reference(archive, "resources.toc")
    toc = dict(**reference, sha256=None, status="absent")
    groups = ()
    if "resources.toc" in archive._dataset_map:
        try:
            if reference["present"] and reference["size"] > policy.max_bytes:
                fail("RESOURCE_TOC_BYTE_LIMIT", "Resource table exceeds decode policy", category="policy")
            chunks = []
            with archive.open_dataset("resources.toc") as stream:
                while chunk := stream.read(min(1024**2, archive.policy.max_read_bytes)):
                    decode.claim_bytes(len(chunk))
                    chunks.append(chunk)
            raw = b"".join(chunks)
            toc.update(sha256=hashlib.sha256(raw).hexdigest(), status="decoded")
            groups = _parse_toc(raw, decode)
        except USPPError as exc:
            if exc.diagnostic.category == "cancelled":
                raise
            diagnostic = exc.diagnostic
            diagnostics.append(Diagnostic(diagnostic.code, diagnostic.message, category=diagnostic.category,
                dataset="resources.toc", member=reference["member"], offset=diagnostic.offset))
            toc["status"] = "limited" if diagnostic.category == "policy" else "unsupported" if diagnostic.category == "unsupported" else "invalid"
    elif any(path.startswith("resources/") for path in archive._dataset_map):
        diagnostics.append(Diagnostic("EMBEDDED_TOC_MISSING", "Resource datasets have no resources.toc index", category="missing_optional", severity="warning"))
    type_counts = Counter(resource_type.raw for _, resource_type, _ in groups)
    url_counts = Counter(url.raw for _, _, urls in groups for url in urls)
    entries, indexed = [], set()
    for group_index, (_, resource_type, urls) in enumerate(groups):
        for url_index, url in enumerate(urls):
            budget.check()
            status, payload, metadata = "unresolved", None, None
            match = re.fullmatch(r"/[^?#\x00]+\?version=([a-f0-9]{40}\.image)", url.text or "")
            if type_counts[resource_type.raw] > 1 or url_counts[url.raw] > 1:
                status = "ambiguous"
            elif resource_type.text == "Alg::ResourceImage" and match is not None:
                payload = _dataset_reference(archive, "resources/" + match[1])
                metadata = _dataset_reference(archive, "resources/.alg_meta/" + match[1])
                status = "matched" if payload["present"] else "missing"
                indexed.update(ref["dataset"] for ref in (payload, metadata) if ref["present"])
            if status != "matched":
                diagnostics.append(Diagnostic("EMBEDDED_RESOURCE_" + status.upper(), "Resource table entry has no unique supported payload association",
                    category="missing_resource" if status == "missing" else "unsupported", severity="warning",
                    dataset="resources.toc", member=toc["member"], offset=url.offset))
            identity = hashlib.sha256(canonical(dict(source=source, group=group_index, url=url_index))).hexdigest()[:32]
            entries.append(EmbeddedResource("embedded-" + identity, group_index, url_index, resource_type, url,
                                            source, toc, status, payload, metadata))
    unindexed = [path for path in archive._dataset_map if path.startswith("resources/") and path not in indexed]
    if archive._fingerprint(budget.check) != source:
        fail("SOURCE_CHANGED", "Source or embedded-resource implementation changed during inspection", category="unsupported")
    details = dict(status="partial" if diagnostics or any(e.status != "matched" for e in entries) else "inspected",
        toc=toc, entry_count=len(entries),
        policies=dict(archive=asdict(archive.policy), decode=asdict(policy), export=asdict(export_policy)),
        coverage=dict(mapping="image_version_token_to_logical_dataset", complete_dependency_inventory=False,
            evaluated=False, followed_references=False, unindexed_datasets=unindexed), diagnostics=[d.to_dict() for d in diagnostics])
    result = EmbeddedResources(source, tuple(entries), groups, details, min(archive.policy.max_export_bytes, export_policy.max_output_bytes))
    return result


def export_embedded_resource_inventory(archive, output, *, include_values=False, max_embed_bytes=1024**2, **options):
    policy = options.get("export_policy") or ExportPolicy()
    if not isinstance(policy, ExportPolicy):
        raise TypeError("export_policy must be ExportPolicy")
    budget = ExportBudget(policy, options.get("cancel"))
    inventory = inspect_embedded_resources(archive, **options)
    value = inventory.to_dict(include_values=include_values, max_embed_bytes=max_embed_bytes, _check=budget.check)
    class Target:
        def write(self, data):
            budget.check()
            stream.write(data)
    with staged_file(archive, output) as stream:
        _write_json(Target(), value, inventory.max_output_bytes)
        if archive._fingerprint(budget.check) != plain(inventory.source):
            fail("SOURCE_CHANGED", "Source changed before inventory publication", category="unsupported")
        budget.check()
    return value


def extract_embedded_resource(archive, resource, output, *, part="payload", export_policy=None, cancel=None):
    if not isinstance(resource, EmbeddedResource):
        raise TypeError("resource must be EmbeddedResource")
    if part not in ("payload", "metadata"):
        raise ValueError("part must be payload or metadata")
    policy = export_policy if export_policy is not None else ExportPolicy()
    if not isinstance(policy, ExportPolicy):
        raise TypeError("export_policy must be ExportPolicy")
    budget = ExportBudget(policy, cancel)
    with resource._open(archive, part, policy, cancel) as reader, staged_file_path(archive, output) as (_, target):
        while chunk := reader.read(min(1024**2, archive.policy.max_read_bytes)):
            budget.check()
            target.write(chunk)
        binding = reader.binding()
        target.seek(0)
        digest, size = hashlib.sha256(), 0
        while chunk := target.read(1024**2):
            budget.check()
            size += len(chunk)
            digest.update(chunk)
        if size != binding["size"] or digest.hexdigest() != binding["sha256"]:
            fail("EMBEDDED_COPY_MISMATCH", "Staged native resource bytes differ from the verified source")
        if archive._fingerprint(budget.check) != plain(resource.source):
            fail("SOURCE_CHANGED", "Archive changed before native resource publication", category="unsupported")
        budget.check()
    return dict(schema_version="1.0", kind="uspp-embedded-resource-extraction", status="success", source=plain(resource.source),
                resource_id=resource.id, part=part, binding=binding, format="native_resource_bytes", evaluated=False)
