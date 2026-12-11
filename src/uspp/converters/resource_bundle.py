"""A source-bound bundle of explicit external dependencies and their provenance."""
from dataclasses import asdict, dataclass
import hashlib
from ..diagnostics import Diagnostic, USPPError, fail
from ..exporters import _write_json, staged_directory
from ..models import DecodePolicy, plain, ExportBudget, ExportPolicy
from ..resources import FileResourceResolver, ResourceReference
from ..selection import select_values
from .base import ExportPlan


@dataclass(frozen=True)
class ResourceScope:
    references: tuple[ResourceReference, ...]

    def __post_init__(self):
        if not isinstance(self.references, (tuple, list)) or not self.references:
            raise ValueError("resource scope must contain explicit references")
        if any(not isinstance(value, ResourceReference) for value in self.references):
            raise TypeError("resource scope requires ResourceReference values")
        if len({value.id for value in self.references}) != len(self.references):
            raise ValueError("resource reference identifiers must be unique")
        object.__setattr__(self, "references", tuple(self.references))

    def to_dict(self):
        return dict(references=[reference.to_dict() for reference in self.references])

    @classmethod
    def from_dict(cls, value):
        try:
            if not isinstance(value["references"], list):
                raise ValueError("resource scope requires a references list")
            return cls(**{**value, "references": tuple(ResourceReference.from_dict(reference) for reference in value["references"])})
        except (KeyError, TypeError) as exc:
            raise ValueError("resource scope requires a references list") from exc


class ResourceBundleConverter:
    def __init__(self, *, policy=None, decode_policy=None):
        self.policy = policy if policy is not None else ExportPolicy()
        self.decode_policy = decode_policy if decode_policy is not None else DecodePolicy()
        if not isinstance(self.policy, ExportPolicy) or not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("converter policies must be ExportPolicy and DecodePolicy")

    def capabilities(self):
        return dict(id="resource-bundle", version="1.0", target="uspp-resource-bundle-1.0",
                    output="directory", operations=["capabilities", "analyze", "convert"],
                    evaluation="not_performed", correspondence="caller_asserted")


    def _analyze(self, archive, scope, provider, budget):
        archive._ensure_supported()
        source = archive._fingerprint(budget.check)
        diagnostics = []
        budget.check()
        values = select_values(archive, [reference.selection for reference in scope.references],
                               policy=self.decode_policy, cancel=budget.cancel)
        diagnostics.extend(Diagnostic(**value) for value in values["diagnostics"])
        resources, total = [], 0
        for reference, value in zip(scope.references, values["selections"]):
            budget.check()
            item = dict(id=reference.id, kind=reference.kind, required=reference.required, evidence=reference.evidence,
                        reference=value, status="blocked", file=None, path=None)
            if reference.source is not None and plain(reference.source) != source:
                diagnostics.append(Diagnostic("RESOURCE_SOURCE_MISMATCH", f"Resource {reference.id} was selected from another archive's bytes",
                    dataset=reference.selection.dataset, category="unsupported"))
                resources.append(item)
                continue
            node = value["value"]
            if value["status"] != "selected":
                resources.append(item)
                continue
            if node["kind"] not in ("primitive", "string") or not node["raw"]["$binary"]["length"]:
                diagnostic = Diagnostic("RESOURCE_REFERENCE_INVALID", f"Resource {reference.id} must select a nonempty native string or primitive identifier",
                    dataset=reference.selection.dataset, offset=node["offset"], category="unsupported")
                diagnostics.append(diagnostic)
                item["reference"] = dict(value, status="unavailable", value=None, resolved_path=None,
                                         diagnostics=[diagnostic.to_dict()])
                resources.append(item)
                continue
            try:
                binding = provider.inspect(reference.id, limit=max(0, self.policy.max_output_bytes - total), check=budget.check)
            except USPPError as exc:
                if exc.diagnostic.category == "cancelled":
                    raise
                diagnostic = exc.diagnostic
                optional_missing = not reference.required and diagnostic.code in ("RESOURCE_UNMAPPED", "RESOURCE_MISSING")
                diagnostics.append(Diagnostic(diagnostic.code, f"Resource {reference.id}: {diagnostic.message}",
                    severity="warning" if optional_missing else "error", category=diagnostic.category,
                    dataset=reference.selection.dataset))
                item["status"] = "missing" if optional_missing else "blocked"
            else:
                total += binding["size"]
                item.update(status="available", file=binding, path=f"resources/resource-{reference.id}.bin")
            resources.append(item)
        features = [dict(feature="selected_resource_files", disposition="preserved",
                         evidence="Exact file hashes; association to native fields is an explicit caller assertion"),
                    dict(feature="native_resource_references", disposition="translated", evidence="Source member/hash/offset and original field/item paths retained"),
                    dict(feature="native_project_graph_and_other_members", disposition="omitted", evidence="Bundle contains selected external files and their source reference index only")]
        blocked = any(d.severity == "error" for d in diagnostics)
        if blocked:
            features.append(dict(feature="selected_resource_scope", disposition="blocked", evidence="See resource diagnostics"))
        if archive._fingerprint(budget.check) != source:
            fail("SOURCE_CHANGED", "Source changed during resource analysis", category="unsupported")
        body = dict(schema_version="1.0", kind="uspp-export-plan",
            converter=dict(**self.capabilities(), resources=resources),
            provider=provider.capabilities(), source=source, scope=scope.to_dict(), images=[],
            policies=dict(archive=asdict(archive.policy), decode=asdict(self.decode_policy), export=asdict(self.policy)),
            features=features, losses=[],
            diagnostics=[d.to_dict() for d in diagnostics], status="blocked" if blocked else "ready")
        plan = ExportPlan.create(body)
        return plan

    def _manifest(self, plan):
        resources = plain(plan.payload["converter"]["resources"])
        count = sum(value["status"] == "available" for value in resources)
        return dict(schema_version="1.0", kind="uspp-resource-bundle", status="success" if count == len(resources) else "partial",
            plan_id=plan.plan_id, source=plain(plan.payload["source"]), provider=plain(plan.payload["provider"]), resources=resources,
            features=plain(plan.payload["features"]), requested_resources=len(resources), copied_resources=count,
            correspondence="caller_asserted", evaluation="not_performed", diagnostics=plain(plan.diagnostics))

    def analyze(self, archive, scope, *, provider=None, cancel=None):
        if not isinstance(scope, ResourceScope):
            raise TypeError("scope must be ResourceScope")
        if not isinstance(provider, FileResourceResolver):
            fail("RESOURCE_RESOLVER_REQUIRED", "Select an explicit FileResourceResolver", category="missing_resource")
        return self._analyze(archive, scope, provider, ExportBudget(self.policy, cancel))

    def _verify_copy(self, path, expected, budget):
        digest, size = hashlib.sha256(), 0
        with path.open("rb") as source:
            while chunk := source.read(1024**2):
                budget.check()
                size += len(chunk)
                if size > expected["size"]:
                    fail("RESOURCE_COPY_MISMATCH", "Staged resource size differs from its binding")
                digest.update(chunk)
        if size != expected["size"] or digest.hexdigest() != expected["sha256"]:
            fail("RESOURCE_COPY_MISMATCH", "Staged resource bytes differ from the reviewed binding")

    def convert(self, archive, plan, output, *, provider=None, allow_lossy=False, cancel=None):
        if not isinstance(plan, ExportPlan):
            raise TypeError("plan must be ExportPlan")
        if plan.payload["converter"]["id"] != "resource-bundle":
            fail("EXPORT_PLAN_INVALID", "Plan belongs to another converter", category="unsupported")
        try:
            scope = ResourceScope.from_dict(plain(plan.payload["scope"]))
        except (TypeError, ValueError) as exc:
            raise USPPError("EXPORT_PLAN_INVALID", "Plan has an invalid resource scope") from exc
        if plan.blocked:
            fail("EXPORT_BLOCKED", "Export plan has unresolved blockers", category="unsupported")
        if plan.losses and not allow_lossy:
            fail("LOSS_APPROVAL_REQUIRED", "Explicit approval of the export plan's losses is required", category="unsupported")
        if not isinstance(provider, FileResourceResolver):
            fail("RESOURCE_RESOLVER_REQUIRED", "Select an explicit FileResourceResolver", category="missing_resource")
        budget = ExportBudget(self.policy, cancel)
        fresh = self._analyze(archive, scope, provider, budget)
        if fresh.plan_id != plan.plan_id:
            fail("STALE_EXPORT_PLAN", "Source, scope, implementation, resolver, policies, or resource bytes changed; re-plan", category="unsupported")
        resources = plain(plan.payload["converter"]["resources"])
        count = sum(value["status"] == "available" for value in resources)
        status = "success" if count == len(resources) else "partial"
        manifest = self._manifest(plan)
        with staged_directory(archive, output) as stage:
            total = 0
            for item in resources:
                budget.check()
                if item["status"] != "available":
                    continue
                path = stage / item["path"]
                path.parent.mkdir(exist_ok=True)
                with provider.open(item["id"], expected=item["file"], check=budget.check) as resource, path.open("xb") as target:
                    while chunk := resource.read(provider.policy.max_read_bytes):
                        budget.check()
                        target.write(chunk)
                        total += len(chunk)
                        if total >= self.policy.max_output_bytes:
                            fail("EXPORT_OUTPUT_LIMIT", "Resource bundle exceeds output policy", category="policy")
                self._verify_copy(path, item["file"], budget)
            with (stage / "resources.json").open("xb") as target:
                _write_json(target, manifest, min(archive.policy.max_export_bytes, self.policy.max_output_bytes - total))
            if archive._fingerprint(budget.check) != plan.payload["source"] or provider.capabilities() != plain(plan.payload["provider"]):
                fail("STALE_EXPORT_PLAN", "Source, implementation, or resolver changed before publication", category="unsupported")
            budget.check()
        return dict(status=status, plan_id=plan.plan_id, requested_resources=len(resources), copied_resources=count,
                    manifest="resources.json", coverage="explicit_external_resources", evaluation="not_performed",
                    correspondence="caller_asserted", diagnostics=plain(plan.diagnostics))
