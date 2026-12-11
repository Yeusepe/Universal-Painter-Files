"""Selected dataset metadata as CSV with reversible JSON-valued cells."""
import csv
from dataclasses import asdict, dataclass
import hashlib
import io
import json
from .. import __version__
from .._documents import validate_document
from ..diagnostics import Diagnostic, USPPError, fail
from ..exporters import staged_file
from ..models import DecodePolicy, plain, ExportBudget, ExportPolicy
from .base import ExportPlan


_COLUMNS = ("path", "data_file", "size", "metadata")


@dataclass(frozen=True)
class DatasetCsvScope:
    datasets: tuple[str, ...] | None = None
    columns: tuple[str, ...] = _COLUMNS

    def __post_init__(self):
        validate_document(plain(asdict(self)), "export-plan.schema.json#/$defs/datasetCsvScope")
        for name in ("datasets", "columns"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, tuple(value))

    def to_dict(self):
        return dict(datasets=list(self.datasets) if self.datasets is not None else None,
                    columns=list(self.columns))


class _CsvOutput:
    def __init__(self, limit, check, target=None):
        self.limit, self.check, self.target = limit, check, target
        self.size = 0
        self.digest = hashlib.sha256()

    def write(self, text):
        self.check()
        # JSON cells are ASCII, retaining even unpaired surrogate names exactly.
        data = text.encode("ascii")
        if self.size + len(data) > self.limit:
            fail("EXPORT_OUTPUT_LIMIT", "Dataset CSV exceeds output policy", category="policy")
        self.size += len(data)
        self.digest.update(data)
        if self.target is not None:
            self.target.write(data)
        return len(text)


class DatasetCsvConverter:
    def __init__(self, *, policy=None, decode_policy=None):
        self.policy = policy or ExportPolicy()
        self.decode_policy = decode_policy or DecodePolicy()
        if not isinstance(self.policy, ExportPolicy) or not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("converter policies must be ExportPolicy and DecodePolicy")

    def capabilities(self):
        return dict(id="dataset-csv", version="1.0", sdk_version=__version__,
                    target="uspp-dataset-csv-1.0", output="file", cell_encoding="json",
                    operations=["capabilities", "analyze", "convert"], evaluation="not_required")


    def _cell(self, value, limit, budget):
        parts, size = io.StringIO(), 0
        for part in json.JSONEncoder(ensure_ascii=True, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).iterencode(value):
            budget.check()
            size += len(part)
            if size > limit:
                fail("EXPORT_OUTPUT_LIMIT", "Dataset CSV cell exceeds output policy", category="policy")
            parts.write(part)
        return parts.getvalue()

    def _render(self, datasets, scope, limit, budget, target=None):
        sink = _CsvOutput(limit, budget.check, target)
        writer = csv.writer(sink, lineterminator="\r\n")
        writer.writerow(scope.columns)
        for dataset in datasets:
            budget.check()
            values = dataset.to_dict()
            writer.writerow([self._cell(values[c], limit - sink.size, budget) for c in scope.columns])
        return dict(row_count=len(datasets), size=sink.size, sha256=sink.digest.hexdigest())

    def _analyze(self, archive, scope, budget):
        archive._ensure_supported()
        source = archive._fingerprint(budget.check)
        diagnostics = []
        all_datasets = tuple(archive.iter_datasets())
        if scope.datasets is None:
            datasets = all_datasets
        else:
            if len(scope.datasets) > archive.policy.max_entries:
                fail("DATASET_COUNT_LIMIT", "Dataset selection exceeds archive entry policy", category="policy")
            by_path = {dataset.path: dataset for dataset in all_datasets}
            datasets = tuple(by_path[path] for path in scope.datasets if path in by_path)
            for path in scope.datasets:
                if path not in by_path:
                    diagnostics.append(Diagnostic("DATASET_NOT_FOUND", "Selected dataset does not exist", dataset=path))
        limit = min(self.policy.max_output_bytes, archive.policy.max_export_bytes)
        rendered = self._render(datasets, scope, limit, budget)
        features = [dict(feature="selected_dataset_metadata", disposition="translated",
                         evidence="CSV header selects columns; each cell is an exact JSON value"),
                    dict(feature="dataset_payloads_and_other_members", disposition="omitted",
                         evidence="Metadata inventory only; data_file references refer to the source archive")]
        if any(d.severity == "error" for d in diagnostics):
            features.append(dict(feature="selected_export_scope", disposition="blocked", evidence="See diagnostic codes"))
        if archive._fingerprint(budget.check) != source:
            fail("SOURCE_CHANGED", "Source changed during export analysis", category="unsupported")
        plan = ExportPlan.create(dict(schema_version="1.0", kind="uspp-export-plan",
            converter=dict(**self.capabilities(), output_content=rendered),
            provider={}, source=source, scope=scope.to_dict(),
            policies=dict(archive=asdict(archive.policy), decode=asdict(self.decode_policy), export=asdict(self.policy)),
            features=features, images=[],
            losses=[],
            diagnostics=[d.to_dict() for d in diagnostics],
            status="blocked" if any(d.severity == "error" for d in diagnostics) else "ready"))
        return plan, datasets

    def analyze(self, archive, scope, *, provider=None, cancel=None):
        if not isinstance(scope, DatasetCsvScope):
            raise TypeError("scope must be DatasetCsvScope")
        if provider is not None:
            raise ValueError("dataset-csv does not use an evaluation provider")
        plan, _ = self._analyze(archive, scope, ExportBudget(self.policy, cancel))
        return plan

    def convert(self, archive, plan, output, *, provider=None, allow_lossy=False, cancel=None):
        if not isinstance(plan, ExportPlan):
            raise TypeError("plan must be ExportPlan")
        if provider is not None:
            raise ValueError("dataset-csv does not use an evaluation provider")
        if plan.payload["converter"]["id"] != "dataset-csv":
            fail("EXPORT_PLAN_INVALID", "Plan belongs to another converter", category="unsupported")
        try:
            scope = DatasetCsvScope(**plain(plan.payload["scope"]))
        except (TypeError, ValueError) as exc:
            raise USPPError("EXPORT_PLAN_INVALID", "Plan has an invalid dataset CSV scope") from exc
        if plan.blocked:
            fail("EXPORT_BLOCKED", "Export plan has unresolved blockers", category="unsupported")
        if plan.losses and not allow_lossy:
            fail("LOSS_APPROVAL_REQUIRED", "Explicit approval of the export plan's losses is required", category="unsupported")
        budget = ExportBudget(self.policy, cancel)
        fresh, datasets = self._analyze(archive, scope, budget)
        if fresh.plan_id != plan.plan_id:
            fail("STALE_EXPORT_PLAN", "Source, scope, policies, or converter changed; re-plan", category="unsupported")
        with staged_file(archive, output) as target:
            rendered = self._render(datasets, scope, min(self.policy.max_output_bytes, archive.policy.max_export_bytes), budget, target)
            if rendered != plain(plan.payload["converter"]["output_content"]):
                fail("STALE_EXPORT_PLAN", "CSV content differs from the reviewed plan", category="unsupported")
            if archive._fingerprint(budget.check) != plan.payload["source"]:
                fail("STALE_EXPORT_PLAN", "Source or converter changed before publication", category="unsupported")
            budget.check()
        return dict(status="success", plan_id=plan.plan_id, **rendered, cell_encoding="json",
                    coverage="selected_dataset_metadata", payloads="omitted", diagnostics=[])
