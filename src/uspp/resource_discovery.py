"""Known native resource-field discovery; identifiers never select host files."""
import base64
from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import re
from .models import ExportBudget, ExportPolicy, DecodePolicy, freeze, plain
from ._documents import canonical
from .diagnostics import Diagnostic, fail
from .exporters import _write_json, staged_file
from .resources import ResourceReference
from .selection import SelectedValue, ValueSelection, select_value
from .semantic import inspect_semantics


# Field names are present in all checked-in v8.1/v9/v10/v11/v12 schemas.
_RULES = {
    ("DataBitmap", "urlToBitmapRes"): "image",
    ("DataAdditionalMap", "urlToBitmapRes"): "mesh_map",
    ("DataProcedural", "urlToSbsRes"): "procedural",
    ("SettingsAdditionalMap", "resourceImageUrl"): "mesh_map",
    ("SettingsMaterial", "cubemapUrl"): "environment",
    ("ShaderData", "shaderUrl"): "shader",
    ("MdlData", "mdlPath"): "mdl",
    ("DataColorProfileParameters", "lutURL"): "color_lut",
}




def _parse_cursor(cursor):
    if cursor is None:
        return None, None, 0
    match = re.fullmatch(r"rd1\.([a-f0-9]{64})\.([a-f0-9]{32})\.([1-9][0-9]{0,18})", cursor) if isinstance(cursor, str) and len(cursor) <= 121 else None
    if match is None or int(match[3]) > 2**63 - 1:
        fail("RESOURCE_CURSOR_INVALID", "Expected an opaque resource-discovery continuation cursor")
    return match[1], match[2], int(match[3])


@dataclass(frozen=True)
class ResourceCandidate:
    id: str
    kind: str
    native_type: str
    field_name: str
    owner_offset: int
    ambiguous: bool
    value: SelectedValue
    source: dict

    def __post_init__(self):
        object.__setattr__(self, "source", freeze(plain(self.source)))

    @property
    def usable(self):
        return not self.ambiguous and self.value.node["kind"] == "string" and bool(self.value.node["raw"])

    @property
    def identifier_bytes(self):
        return self.value.node.get("raw") if self.value.node["kind"] == "string" else None

    @property
    def identifier_text(self):
        raw = self.identifier_bytes
        if raw is not None:
            try:
                return raw.decode("utf-8")
            except UnicodeError:
                pass
        return None

    def as_reference(self, *, required, evidence):
        """Caller explicitly decides necessity and file correspondence after review."""
        if not self.usable:
            fail("RESOURCE_CANDIDATE_UNRESOLVED", "Ambiguous, empty or non-string candidate requires native inspection", category="unsupported")
        return ResourceReference(self.id, ValueSelection(self.value.stream.dataset, self.value.path), evidence,
                                 kind=self.kind, required=required, source=self.source)

    def to_dict(self, *, include_values=False):
        node, stream = self.value.node, self.value.stream
        raw = self.identifier_bytes
        identifier = None
        if raw is not None:
            identifier = dict(member=stream.member, source_sha256=stream.source_sha256,
                              offset=node["offset"], length=len(raw))
            if include_values:
                identifier.update(encoding="base64", data=base64.b64encode(raw).decode("ascii"))
        return dict(id=self.id, kind=self.kind, native_type=self.native_type, field_name=self.field_name,
            owner_offset=self.owner_offset, ambiguous=self.ambiguous, usable=self.usable,
            selection=ValueSelection(stream.dataset, self.value.path).to_dict(), resolved_path=list(self.value.resolved_path),
            value_kind=node["kind"], value_offset=node["offset"], identifier=identifier,
            storage="unknown", required=None, resolution="caller_mapping_required")


@dataclass(frozen=True)
class ResourceDiscovery:
    source: dict
    candidates: tuple[ResourceCandidate, ...]
    details: dict
    max_output_bytes: int

    def __post_init__(self):
        object.__setattr__(self, "source", freeze(plain(self.source)))
        object.__setattr__(self, "candidates", tuple(self.candidates))
        object.__setattr__(self, "details", freeze(plain(self.details)))

    @property
    def next_cursor(self):
        return self.details["pagination"]["next_cursor"]

    def to_dict(self, *, include_values=False, max_embed_bytes=1024**2, _check=lambda: None):
        if type(include_values) is not bool or type(max_embed_bytes) is not int or max_embed_bytes < 0:
            raise ValueError("include_values must be boolean and max_embed_bytes nonnegative")
        embedded = 0
        candidates = []
        for candidate in self.candidates:
            _check()
            raw = candidate.identifier_bytes
            if include_values and raw is not None:
                embedded += len(raw)
                if embedded > max_embed_bytes:
                    fail("EMBED_LIMIT", "Discovered identifier bytes exceed embedding policy", category="policy")
            candidates.append(candidate.to_dict(include_values=include_values))
        result = dict(schema_version="1.1", kind="uspp-resource-discovery", source=plain(self.source),
                      candidates=candidates, embedded_bytes=embedded,
                      binary_data="embedded_identifiers" if include_values else "source_references", **plain(self.details))
        return result


def discover_resources(archive, *, dataset_paths=None, policy=None, export_policy=None, max_candidates=1024, cursor=None, cancel=None):
    archive._ensure_supported()
    policy = policy if policy is not None else DecodePolicy()
    export_policy = export_policy if export_policy is not None else ExportPolicy()
    if not isinstance(policy, DecodePolicy) or not isinstance(export_policy, ExportPolicy):
        raise TypeError("policy/export_policy must be DecodePolicy/ExportPolicy")
    if type(max_candidates) is not int or max_candidates < 1:
        raise ValueError("max_candidates must be a positive integer")
    cursor_binding, after, offset = _parse_cursor(cursor)
    budget = ExportBudget(export_policy, cancel)
    source = archive._fingerprint(budget.check)
    paths = tuple(dataset_paths) if dataset_paths is not None else tuple(d.path for d in archive.iter_datasets())
    policies = dict(archive=asdict(archive.policy), decode=asdict(policy), export=asdict(export_policy), max_candidates=max_candidates)
    binding = hashlib.sha256(canonical(dict(source=source, datasets=paths, decode=asdict(policy)))).hexdigest()
    if cursor_binding is not None and cursor_binding != binding:
        fail("RESOURCE_CURSOR_STALE", "Source, dataset order or decode policy changed; restart the scan", category="unsupported")
    class Checkpoint:
        def is_set(self):
            budget.check()
            return False
    cached = archive._resource_inspection
    if cached is not None and cached[0] == binding:
        _, document, references, path_diagnostics = cached
    else:
        archive._resource_inspection = None
        document = inspect_semantics(archive, dataset_paths=paths, policy=policy, cancel=Checkpoint())
        references, path_diagnostics = [], []
        for concept in document.concepts:
            budget.check()
            fields = concept.native["fields"]
            names = Counter()
            for index, field in enumerate(fields):
                if index % 256 == 0:
                    budget.check()
                names[field["name"]] += 1
            for index, field in enumerate(fields):
                budget.check()
                kind = _RULES.get((concept.type_name, field["name"]))
                if kind is None:
                    continue
                path = tuple(concept.provenance.field_path[1::2]) + (index,)
                if len(path) > 128:
                    path_diagnostics.append(Diagnostic("RESOURCE_DISCOVERY_PATH_LIMIT", "Reference path exceeds selection contract; raw source remains available", category="policy", dataset=concept.provenance.dataset))
                    continue
                identity = hashlib.sha256(canonical(dict(dataset=concept.provenance.dataset, path=list(path)))).hexdigest()
                references.append((concept, field["name"], kind, path, identity, names[field["name"]] != 1))
        references, path_diagnostics = tuple(references), tuple(path_diagnostics)
        # One complete inspection per handle; partial scans remain retryable.
        if document.status == "inspected":
            archive._resource_inspection = (binding, document, references, path_diagnostics)
    budget.check()
    if offset > len(references):
        if document.status == "partial":
            fail("RESOURCE_CURSOR_UNAVAILABLE", "The bounded scan could not verify the continuation position; inspect the source or restart with a different scope/policy", category="unsupported")
        fail("RESOURCE_CURSOR_INVALID", "Continuation position is beyond the discovered source candidates")
    if cursor is not None and references[offset - 1][4][:32] != after:
        fail("RESOURCE_CURSOR_INVALID", "Continuation position does not match the source candidate")
    diagnostics = [*document.diagnostics, *path_diagnostics]
    candidates = []
    streams = {stream.dataset: stream for stream in document.streams}
    page = references[offset:offset + max_candidates]
    truncated = offset + len(page) < len(references)
    for concept, field_name, kind, path, identity, ambiguous in page:
        budget.check()
        selected = select_value(streams[concept.provenance.dataset], path, _check=budget.check)
        candidate = ResourceCandidate("resource-" + identity[:32], kind, concept.type_name, field_name,
            concept.provenance.offset, ambiguous, selected, source)
        candidates.append(candidate)
        if not candidate.usable:
            diagnostics.append(Diagnostic("RESOURCE_CANDIDATE_UNRESOLVED", "Known reference field is ambiguous, empty or not a string; no resolution inferred",
                severity="warning", category="unsupported", dataset=concept.provenance.dataset, offset=selected.node["offset"]))
    if truncated:
        diagnostics.append(Diagnostic("RESOURCE_DISCOVERY_LIMIT", "Page limit reached; use pagination.next_cursor for remaining known fields", category="policy"))
    if archive._fingerprint(budget.check) != source:
        fail("SOURCE_CHANGED", "Source changed during the scan", category="unsupported")
    next_cursor = f"rd1.{binding}.{candidates[-1].id.removeprefix('resource-')}.{offset + len(candidates)}" if truncated else None
    details = dict(status="partial" if document.status == "partial" or any(d.severity == "error" for d in diagnostics) else "inspected",
        source_version=plain(document.source_version), candidate_count=len(candidates),
        policies=policies, pagination=dict(offset=offset, returned=len(candidates), has_more=truncated, next_cursor=next_cursor),
        streams=[dict(dataset=s.dataset, member=s.member, status=s.status, sha256=s.source_sha256) for s in document.streams],
        coverage=dict(mapping="known_native_resource_fields_only", complete_dependency_inventory=False, truncated=truncated,
                      unattempted_datasets=list(document.unattempted_datasets), evaluated=False, followed_references=False),
        diagnostics=[d.to_dict() for d in diagnostics])
    result = ResourceDiscovery(source, tuple(candidates), details, min(archive.policy.max_export_bytes, export_policy.max_output_bytes))
    return result


def export_resource_discovery(archive, output, *, include_values=False, max_embed_bytes=1024**2, **options):
    policy = options.get("export_policy")
    policy = policy if policy is not None else ExportPolicy()
    if not isinstance(policy, ExportPolicy):
        raise TypeError("export_policy must be ExportPolicy")
    budget = ExportBudget(policy, options.get("cancel"))
    discovery = discover_resources(archive, **options)
    value = discovery.to_dict(include_values=include_values, max_embed_bytes=max_embed_bytes, _check=budget.check)
    class Target:
        def write(self, data):
            budget.check()
            stream.write(data)
    with staged_file(archive, output) as stream:
        _write_json(Target(), value, discovery.max_output_bytes)
        if archive._fingerprint(budget.check) != plain(discovery.source):
            fail("SOURCE_CHANGED", "Source changed before discovery publication", category="unsupported")
        budget.check()
    return value
