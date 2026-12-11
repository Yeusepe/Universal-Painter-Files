"""Explicit native field/item selection with exact source provenance."""
from collections.abc import Mapping
from dataclasses import dataclass
from .codecs.hbo import DecodeBudget
from ._documents import load_document, validate_document
from .diagnostics import Diagnostic, USPPError, fail
from .exporters import _write_json, staged_file
from .models import DecodePolicy, DecodedStream, _binary_view, plain


def _path(value):
    return tuple(step if isinstance(step, str) else int(step) for step in value)


@dataclass(frozen=True)
class ValueSelection:
    dataset: str
    path: tuple[str | int, ...] = ()

    def __post_init__(self):
        validate_document(dict(dataset=self.dataset, path=plain(self.path)), "value-selection.schema.json#/$defs/request")
        object.__setattr__(self, "path", _path(self.path))

    def to_dict(self):
        return dict(dataset=self.dataset, path=list(self.path))

    @classmethod
    def from_dict(cls, value):
        try:
            return cls(**value)
        except TypeError as exc:
            raise ValueError("selection requires dataset and optional path") from exc


def load_selections(path):
    """Load bounded strict JSON requests, never code or archive-selected commands."""
    config = load_document(path)
    try:
        validate_document(config, "value-selection.schema.json#/$defs/requestDocument")
        return tuple(ValueSelection.from_dict(value) for value in config["selections"])
    except (TypeError, ValueError) as exc:
        raise USPPError("SELECTION_CONFIGURATION", str(exc)) from exc


@dataclass(frozen=True)
class SelectedValue:
    stream: DecodedStream
    path: tuple
    resolved_path: tuple
    node: Mapping

    def to_dict(self, *, embed_binary=False, max_embed_bytes=1024**2, _check=None):
        stream = self.stream
        value, embedded = _binary_view(self.node, dataset=stream.dataset, member=stream.member,
            digest=stream.source_sha256, embed_binary=embed_binary, max_embed_bytes=max_embed_bytes, check=_check)
        return dict(schema_version="1.0", kind="uspp-selected-value", status="selected",
                    dataset=stream.dataset, member=stream.member, encoding=stream.encoding,
                    data_version=stream.data_version, decoded_status=stream.status,
                    path=list(self.path), resolved_path=list(self.resolved_path), value=value,
                    raw_source=dict(member=stream.member, sha256=stream.source_sha256, size=stream.source_size),
                    inspection_only=True, embedded_bytes=embedded,
                    diagnostics=[d.to_dict() for d in stream.diagnostics])


def select_value(stream, path=(), *, _check=None):
    """Strings require a unique object field; indexes select a field or array item."""
    if not isinstance(stream, DecodedStream):
        raise TypeError("stream must be DecodedStream")
    validate_document(plain(path), "value-selection.schema.json#/$defs/path")
    path = _path(path)
    if stream.status != "decoded" or stream.tree is None:
        fail("SELECTION_UNAVAILABLE", "Native value selection requires a fully decoded stream; original member remains available",
             category="unsupported", dataset=stream.dataset, member=stream.member)
    node, resolved = stream.tree, []
    for step in path:
        if _check:
            _check()
        kind = node["kind"]
        location = dict(dataset=stream.dataset, member=stream.member, offset=node["offset"])
        if kind == "object":
            fields = node["fields"]
            if isinstance(step, str):
                indexes = []
                for index, field in enumerate(fields):
                    if _check and index % 256 == 0:
                        _check()
                    if field["name"] == step:
                        indexes.append(index)
                        if len(indexes) > 1:
                            fail("SELECTION_AMBIGUOUS", "Field name is duplicated; select its numeric field index", category="unsupported", **location)
                if not indexes:
                    fail("SELECTION_NOT_FOUND", "Object has no field with the selected name", **location)
                index = indexes[0]
            else:
                index = step
                if index >= len(fields):
                    fail("SELECTION_NOT_FOUND", "Object field index is out of range", **location)
            node = fields[index]["value"]
            resolved.extend(("fields", index))
        elif kind == "array":
            if type(step) is not int:
                fail("SELECTION_PATH_INVALID", "Array selection requires a numeric item index", **location)
            if step >= len(node["items"]):
                fail("SELECTION_NOT_FOUND", "Array item index is out of range", **location)
            node = node["items"][step]
            resolved.extend(("items", step))
        else:
            fail("SELECTION_PATH_INVALID", "Cannot traverse into a primitive, string, or null value", **location)
    if _check:
        _check()
    return SelectedValue(stream, path, tuple(resolved), node)


def _unavailable(selection, diagnostics, stream=None, dataset=None):
    member = stream.member if stream else dataset.data_file if dataset else None
    size = stream.source_size if stream else dataset.size if dataset else None
    return dict(schema_version="1.0", kind="uspp-selected-value", status="unavailable",
                dataset=selection.dataset, member=member,
                encoding=stream.encoding if stream else None, data_version=stream.data_version if stream else None,
                decoded_status=stream.status if stream else None, path=list(selection.path), resolved_path=None,
                value=None, raw_source=dict(member=member,
                    sha256=stream.source_sha256 if stream else None, size=size),
                inspection_only=True, embedded_bytes=0, diagnostics=[d.to_dict() for d in diagnostics])


def select_values(archive, selections, *, policy=None, embed_binary=False, max_embed_bytes=1024**2, cancel=None):
    """Read selected native values; independent unavailable values produce partial output.

    Each dataset decodes once under a shared scan budget. The deadline includes
    decoding, traversal, and JSON view generation; cancellation raises immediately.
    """
    if type(max_embed_bytes) is not int or max_embed_bytes < 0:
        raise ValueError("max_embed_bytes must be a nonnegative integer")
    policy = policy if policy is not None else DecodePolicy()
    if not isinstance(policy, DecodePolicy):
        raise TypeError("policy must be DecodePolicy")
    budget = DecodeBudget(policy, cancel)
    budget.check()
    requests = []
    for value in selections:
        budget.check()
        if not isinstance(value, ValueSelection):
            raise TypeError("selections must contain ValueSelection objects")
        requests.append(value)
    selections = requests
    datasets = {dataset.path: dataset for dataset in archive.iter_datasets()}
    paths = tuple(dict.fromkeys(value.dataset for value in selections if value.dataset in datasets))
    streams = {stream.dataset: stream for stream in archive.iter_decoded(dataset_paths=paths, policy=policy, cancel=cancel)}
    results, diagnostics, embedded = [], [], 0
    budget.check()
    for selection in selections:
        budget.check()
        stream = streams.get(selection.dataset)
        if stream is None:
            diagnostic = Diagnostic("DATASET_NOT_FOUND" if selection.dataset not in datasets else "SELECTION_NOT_ATTEMPTED",
                "Selected dataset does not exist" if selection.dataset not in datasets else "Shared decode limits prevented inspecting this dataset",
                dataset=selection.dataset, member=datasets[selection.dataset].data_file if selection.dataset in datasets else None,
                category="invalid" if selection.dataset not in datasets else "policy")
            result = _unavailable(selection, (diagnostic,), dataset=datasets.get(selection.dataset))
        elif stream.status != "decoded":
            problems = stream.diagnostics or (Diagnostic("SELECTION_NOT_HBO", "Dataset has no supported structured HBO view", category="unsupported",
                                                       dataset=stream.dataset, member=stream.member),)
            result = _unavailable(selection, problems, stream)
        else:
            try:
                selected = select_value(stream, selection.path, _check=budget.check)
            except USPPError as exc:
                if exc.diagnostic.category in ("cancelled", "policy"):
                    raise
                result = _unavailable(selection, (exc.diagnostic,), stream)
            else:
                result = selected.to_dict(embed_binary=embed_binary, max_embed_bytes=max_embed_bytes - embedded, _check=budget.check)
        embedded += result["embedded_bytes"]
        results.append(result)
        diagnostics.extend(result["diagnostics"])
    status = "empty" if not results else "selected" if all(item["status"] == "selected" for item in results) else "partial"
    result = dict(schema_version="1.0", kind="uspp-value-selection", status=status, selections=results,
        requested_values=len(selections), selected_values=sum(item["status"] == "selected" for item in results),
        embedded_bytes=embedded, binary_data="embedded_values" if embed_binary else "source_references",
        reference_base="source_archive_members", inspection_only=True, diagnostics=diagnostics)
    return result


def export_selection(archive, selections, output, **options):
    """Write a bounded, versioned selection document to a new staged destination."""
    policy = options.get("policy")
    policy = policy if policy is not None else DecodePolicy()
    if not isinstance(policy, DecodePolicy):
        raise TypeError("policy must be DecodePolicy")
    budget = DecodeBudget(policy, options.get("cancel"))
    budget.check()
    result = select_values(archive, selections, **options)
    class Target:
        def write(self, data):
            budget.check()
            stream.write(data)
    with staged_file(archive, output) as stream:
        _write_json(Target(), result, archive.policy.max_export_bytes, compact=True)
        budget.check()
    return result
