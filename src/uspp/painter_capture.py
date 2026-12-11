"""Prepared, source-bound native copies for explicit Painter evaluation."""
from dataclasses import asdict, dataclass
import hashlib
from pathlib import Path
from .backends import ConversionPlan, LegacyBackend
from ._documents import canonical, load_document, validate_document
from .models import ExportBudget, ExportPolicy, ArchivePolicy, DecodePolicy, freeze, plain
from .diagnostics import USPPError, fail
from .evaluation import TextureScope
from .evaluation_bundle import EvaluationBundle, _graph
from .exporters import _write_json, staged_directory
from .resources import FileResourceResolver, ResourcePolicy
from .semantic import children, inspect_semantics, text


@dataclass(frozen=True)
class CaptureSettings:
    interpretations: dict
    bit_depth: int = 16
    resolution_log2: int = 10
    padding: str = "transparent"
    dilation: int = 0

    def __post_init__(self):
        validate_document(self.to_dict(), "prepared-capture.schema.json#/$defs/settings")
        if any(type(getattr(self, name)) is not int for name in ("bit_depth", "resolution_log2", "dilation")):
            raise ValueError("capture depth, resolution and dilation require Python integers")
        interpretations = plain(self.interpretations)
        for channel, value in interpretations.items():
            if value["color_space"].strip().lower() in ("unknown", "unspecified"):
                raise ValueError("unknown color interpretation cannot satisfy capture requests")
            if channel in ("roughness", "metallic", "height") and value.get("component") != "r":
                raise ValueError("scalar capture needs the explicit single-component r interpretation")
            if channel in ("base_color", "normal") and value.get("component") is not None:
                raise ValueError("RGB capture does not select a scalar component")
            if channel == "normal" and value.get("normal_convention") is None:
                raise ValueError("normal capture requires an explicit normal convention")
        object.__setattr__(self, "interpretations", freeze(interpretations))

    def to_dict(self):
        return dict(interpretations=plain(self.interpretations), bit_depth=self.bit_depth,
                    resolution_log2=self.resolution_log2, padding=self.padding, dilation=self.dilation)


def _source_scope(archive, scope, decode_policy, cancel):
    document = inspect_semantics(archive, dataset_paths=(scope.dataset,), policy=decode_policy, cancel=cancel)
    if any(d.severity == "error" for d in document.diagnostics):
        fail("CAPTURE_GRAPH_INVALID", "Native capture scope has unresolved graph diagnostics", category="unsupported")
    stack, graph = _graph(document, scope)
    if any(len([c for c in stack.channels if c.semantic == channel]) != 1 for channel in scope.channels):
        fail("CHANNEL_MAPPING_UNKNOWN", "Capture requires unique native channel mappings", category="unsupported")
    material_name = text(stack.material.native, "sceneMaterialName")
    stack_label = text(stack.stack.native, "label") or None
    version = plain(document.source_version)
    if type(version.get("major")) is not int or type(version.get("minor", 0)) is not int:
        fail("CAPTURE_VERSION_UNKNOWN", "Capture requires an explicit saved native source revision", category="unsupported")
    target = str(version["major"]) + (f".{version['minor']}" if version.get("minor", 0) else "")
    selector = dict(material_name=material_name, stack_label=stack_label,
                    source_stack_count=len(children(stack.material.native, "stacks")), source_version=target)
    if not material_name or len(material_name) > 4096 or "/" in material_name or stack_label is not None and (len(stack_label) > 4096 or "/" in stack_label) or stack_label is None and (selector["source_stack_count"] != 1 or scope.stack_index != 0):
        fail("CAPTURE_SELECTOR_UNKNOWN", "Native material/stack names do not establish a unique runtime export root", category="unsupported")
    return graph, selector


@dataclass(frozen=True)
class PreparedCapture:
    payload: dict

    def __post_init__(self):
        try:
            value = plain(self.payload)
            validate_document(value, "prepared-capture.schema.json", "PREPARED_CAPTURE_INVALID")
            body = {key: item for key, item in value.items() if key != "job_id"}
            if hashlib.sha256(canonical(body)).hexdigest() != value["job_id"] or len(canonical(value)) > 16 * 1024**2:
                raise ValueError("prepared capture content binding/size is invalid")
            scope = TextureScope(**value["blueprint"]["scope"])
            settings = CaptureSettings(**value["settings"])
            policies = value["policies"]
            for name, kind in (("archive", ArchivePolicy), ("decode", DecodePolicy), ("export", ExportPolicy)):
                kind(**policies[name])
            export_policy = ExportPolicy(**policies["export"])
            if set(settings.interpretations) != set(scope.channels):
                raise ValueError("capture settings do not match selected channels")
            if len(scope.channels) * len(scope.tiles) > export_policy.max_images or 2**(2 * settings.resolution_log2) > export_policy.max_image_pixels:
                raise ValueError("capture scope exceeds prepared policies")
            selector = value["selector"]
            if selector["stack_label"] is None and (selector["source_stack_count"] != 1 or scope.stack_index != 0):
                raise ValueError("unnamed native stacks require an unambiguous single stack")
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise USPPError("PREPARED_CAPTURE_INVALID", str(exc)) from exc
        object.__setattr__(self, "payload", freeze(value))

    @classmethod
    def create(cls, body):
        body = plain(body)
        body["job_id"] = hashlib.sha256(canonical(body)).hexdigest()
        return cls(body)

    @classmethod
    def from_dict(cls, value):
        return cls(value)

    @classmethod
    def load(cls, directory):
        return cls.from_dict(load_document(Path(directory) / "capture-request.json"))

    def to_dict(self):
        return plain(self.payload)

    def verify(self, archive, directory, *, policy=None, cancel=None, check=None):
        archive._ensure_supported()
        current = self
        recorded = plain(current.payload["policies"])
        policy = policy if policy is not None else ExportPolicy(**recorded["export"])
        if not isinstance(policy, ExportPolicy):
            raise TypeError("policy must be ExportPolicy")
        check = check if check is not None else ExportBudget(policy, cancel).check
        if asdict(archive.policy) != recorded["archive"] or any(
                getattr(policy, name) != value for name, value in recorded["export"].items() if name != "max_milliseconds"):
            fail("STALE_CAPTURE", "Prepared operation policies changed; prepare again", category="unsupported")
        directory = Path(directory).resolve()
        if archive._fingerprint(check) != current.payload["blueprint"]["source"]:
            fail("STALE_CAPTURE", "Prepared source changed; prepare again", category="unsupported")
        graph, selector = _source_scope(archive, TextureScope(**plain(current.payload["blueprint"]["scope"])), DecodePolicy(**recorded["decode"]), cancel)
        if graph != plain(current.payload["blueprint"]["graph"]) or selector != plain(current.payload["selector"]):
            fail("STALE_CAPTURE", "Prepared source graph or runtime selectors changed", category="unsupported")
        plan_path = directory / "conversion-plan.json"
        if plan_path.is_symlink():
            fail("PREPARED_CAPTURE_LINK", "Prepared conversion proof cannot be a symbolic link", category="unsupported")
        plan = ConversionPlan.load(plan_path)
        if hashlib.sha256(canonical(plan.to_dict())).hexdigest() != current.payload["conversion_plan_sha256"] or plan.blocked or plan.native_losses:
            fail("STALE_CAPTURE", "Prepared conversion proof changed or contains native losses/blockers", category="unsupported")
        if {key: plan.payload["source"][key] for key in ("sha256", "size")} != plain(current.payload["blueprint"]["source"]) or plan.payload["source"]["format"] != "uspp" or plan.payload["target_painter"] != current.payload["selector"]["source_version"]:
            fail("STALE_CAPTURE", "Native reconstruction proof belongs to another source/version", category="unsupported")
        if any(plain(plan.payload["policies"][name]) != recorded[name] for name in ("archive", "decode")):
            fail("STALE_CAPTURE", "Native reconstruction policies differ from prepared capture", category="unsupported")
        native = directory / "project.spp"
        if native.is_symlink():
            fail("PREPARED_CAPTURE_LINK", "Prepared native copy cannot be a symbolic link", category="unsupported")
        resolver = FileResourceResolver({"native": native}, policy=ResourcePolicy(
            max_file_bytes=archive.policy.max_total_bytes, max_milliseconds=policy.max_milliseconds))
        binding = resolver.inspect("native", limit=current.payload["native"]["size"], check=check)
        if any(binding[key] != current.payload["native"][key] for key in ("sha256", "size")):
            fail("STALE_CAPTURE", "Prepared native copy differs from its reviewed bytes", category="unsupported")
        check()
        return current


def prepare_capture(archive, scope, output, *, backend, settings, policy=None, cancel=None):
    """Build a new same-revision native copy without migration loss or app execution."""
    if not isinstance(backend, LegacyBackend) or not isinstance(scope, TextureScope) or not isinstance(settings, CaptureSettings):
        raise TypeError("backend, scope, settings must be LegacyBackend, TextureScope, CaptureSettings")
    archive._ensure_supported()
    if backend.archive_policy != archive.policy:
        fail("CAPTURE_POLICY_MISMATCH", "Archive and reconstruction must use the same archive limits", category="unsupported")
    policy = policy if policy is not None else ExportPolicy()
    if not isinstance(policy, ExportPolicy):
        raise TypeError("policy must be ExportPolicy")
    if set(scope.channels) != set(settings.interpretations):
        fail("CAPTURE_SETTINGS_SCOPE", "Interpretations must exactly match selected channels")
    if len(scope.channels) * len(scope.tiles) > policy.max_images or 2**(2 * settings.resolution_log2) > policy.max_image_pixels:
        fail("CAPTURE_SCOPE_LIMIT", "Selected image count/resolution exceeds capture policy", category="policy")
    budget = ExportBudget(policy, cancel)
    source = archive._fingerprint(budget.check)
    graph, selector = _source_scope(archive, scope, backend.decode_policy, cancel)
    target = selector["source_version"]
    plan = backend.plan(archive.path, target, cancel=cancel)
    if plan.blocked or plan.native_losses:
        fail("CAPTURE_RECONSTRUCTION_BLOCKED", "Capture requires unblocked same-revision reconstruction with no native losses", category="unsupported")
    if {key: plan.payload["source"][key] for key in ("sha256", "size")} != source:
        fail("STALE_CAPTURE", "Source changed during native capture planning", category="unsupported")
    blueprint = EvaluationBundle.from_dict(dict(schema_version="1.0", kind="uspp-evaluated-images", status="partial",
        source=source, scope=scope.to_dict(), graph=graph, images=[], coverage="full_stack_channels",
        producer=dict(id="uspp-painter-capture", version="pending", evidence="Prepared native copy only; pixels have not been evaluated")))
    budget.check()
    with staged_directory(archive, output) as stage:
        # Archive-only extensions stay in the original USPP, outside this private evaluation copy.
        result = backend.build(archive.path, plan, stage / "project.spp", allow_lossy=bool(plan.losses), cancel=cancel)
        native = FileResourceResolver({"native": stage / "project.spp"}, policy=ResourcePolicy(
            max_file_bytes=backend.policy.max_temp_bytes, max_milliseconds=policy.max_milliseconds)).inspect("native", check=budget.check)
        if native["sha256"] != result.sha256 or native["size"] != result.size:
            fail("CAPTURE_NATIVE_MISMATCH", "Reconstructed native bytes differ from the backend result")
        plan.save(stage / "conversion-plan.json")
        job = PreparedCapture.create(dict(schema_version="1.0", kind="uspp-prepared-capture", blueprint=blueprint.to_dict(),
            native=dict(path="project.spp", sha256=native["sha256"], size=native["size"]), conversion_plan="conversion-plan.json",
            conversion_plan_sha256=hashlib.sha256(canonical(plan.to_dict())).hexdigest(), native_validation=plain(result.details),
            selector=selector, settings=settings.to_dict(), policies=dict(archive=asdict(archive.policy), decode=asdict(backend.decode_policy), export=asdict(policy)),
            capture_tested=False))
        with (stage / "capture-request.json").open("xb") as target_file:
            _write_json(target_file, job.to_dict(), min(archive.policy.max_export_bytes, 16 * 1024**2))
        if archive._fingerprint(budget.check) != source:
            fail("STALE_CAPTURE", "Source changed before capture preparation publication", category="unsupported")
        budget.check()
    return job
