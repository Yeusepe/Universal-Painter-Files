"""Reviewed numeric sample export from a single embedded image to untagged PNG."""
from dataclasses import asdict, dataclass
import hashlib
from .._documents import validate_document
from .._png import png_info
from ..diagnostics import Diagnostic, USPPError, fail
from ..embedded_resources import inspect_embedded_resources
from ..exporters import staged_file_path
from ..models import DecodePolicy, plain, ExportBudget, ExportPolicy
from ..native_image import decode_embedded_image, decode_image_dataset, _png_bytes, _check_png
from .base import ExportPlan


@dataclass(frozen=True)
class EmbeddedPngScope:
    resource_id: str | None = None
    alpha_mode: str | None = None
    evidence: str | None = None
    dataset: str | None = None

    def __post_init__(self):
        validate_document(self.to_dict(), "native-image.schema.json#/$defs/scope")

    def to_dict(self):
        return asdict(self)


class EmbeddedPngConverter:
    def __init__(self, *, policy=None, decode_policy=None):
        self.policy = policy if policy is not None else ExportPolicy()
        self.decode_policy = decode_policy if decode_policy is not None else DecodePolicy()
        if not isinstance(self.policy, ExportPolicy) or not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("converter policies must be ExportPolicy and DecodePolicy")

    def capabilities(self):
        return dict(id="embedded-png", version="1.0", target="png-numeric-samples-1.0",
                    output="file", operations=["capabilities", "analyze", "convert"], evaluation="not_performed")


    def _analyze(self, archive, scope, budget):
        archive._ensure_supported()
        source = archive._fingerprint(budget.check)
        diagnostics, image, provider = [], None, {}
        class Checkpoint:
            def is_set(self):
                budget.check()
                return False
        try:
            if scope.dataset is not None:
                image = decode_image_dataset(archive, scope.dataset, policy=self.policy, decode_policy=self.decode_policy, cancel=Checkpoint())
            else:
                inventory = inspect_embedded_resources(archive, policy=self.decode_policy, export_policy=self.policy, cancel=Checkpoint())
                if inventory.details["toc"]["status"] != "decoded":
                    fail("EMBEDDED_INVENTORY_INCOMPLETE", "Decode the embedded resource table before planning image output", category="unsupported")
                resource = inventory.get(scope.resource_id)
                image = decode_embedded_image(archive, resource, policy=self.policy, decode_policy=self.decode_policy, cancel=Checkpoint())
            _check_png(image, scope.alpha_mode)
            provider = dict(id="uspp-native-image-decoder", version="1.0", codec=plain(image.codec))
        except USPPError as exc:
            if exc.diagnostic.category == "cancelled":
                raise
            diagnostics.append(exc.diagnostic)
        features = [dict(feature="selected_numeric_image_samples", disposition="preserved" if image is not None else "blocked", evidence="Exact decoded samples and declared channel/byte-order conversion" if image is not None else "Decoded sample coverage is unavailable; see diagnostics"),
                    dict(feature="image_file_encoding", disposition="translated", evidence="Raw LZ4 native storage to untagged, non-interlaced PNG"),
                    dict(feature="project_graph_native_container_and_resource_metadata", disposition="omitted", evidence="Only the selected image samples are encoded"),
                    dict(feature="color_space_and_material_evaluation", disposition="omitted", evidence="No color transform, color tag, channel/tile assignment or material evaluation is inferred")]
        if diagnostics:
            features.append(dict(feature="selected_image_export", disposition="blocked", evidence="See native image diagnostics"))
        body = dict(schema_version="1.0", kind="uspp-export-plan", source=source, scope=scope.to_dict(), provider=provider, images=[],
            converter=dict(**self.capabilities(),
                native=image.to_dict(_check=budget.check) if image is not None else None),
            policies=dict(archive=asdict(archive.policy), decode=asdict(self.decode_policy), export=asdict(self.policy)),
            features=features, losses=[],
            diagnostics=[d.to_dict() for d in diagnostics], status="blocked" if diagnostics else "ready")
        if archive._fingerprint(budget.check) != source:
            fail("SOURCE_CHANGED", "Source changed during planning", category="unsupported")
        return ExportPlan.create(body), image

    def analyze(self, archive, scope, *, provider=None, cancel=None):
        if not isinstance(scope, EmbeddedPngScope):
            raise TypeError("scope must be EmbeddedPngScope")
        if provider is not None:
            raise TypeError("embedded PNG export does not use an evaluation provider")
        return self._analyze(archive, scope, ExportBudget(self.policy, cancel))[0]

    def convert(self, archive, plan, output, *, provider=None, allow_lossy=False, cancel=None):
        if not isinstance(plan, ExportPlan):
            raise TypeError("plan must be ExportPlan")
        if plan.payload["converter"]["id"] != "embedded-png":
            fail("EXPORT_PLAN_INVALID", "Plan belongs to another converter", category="unsupported")
        if plan.blocked:
            fail("EXPORT_BLOCKED", "PNG plan has unresolved blockers", category="unsupported")
        if provider is not None:
            raise TypeError("embedded PNG export does not use an evaluation provider")
        try:
            scope = EmbeddedPngScope(**plain(plan.payload["scope"]))
        except (TypeError, ValueError) as exc:
            raise USPPError("EXPORT_PLAN_INVALID", "Invalid embedded PNG scope") from exc
        budget = ExportBudget(self.policy, cancel)
        fresh, image = self._analyze(archive, scope, budget)
        if fresh.plan_id != plan.plan_id:
            fail("STALE_EXPORT_PLAN", "Source, samples, assertions or policies changed; re-plan", category="unsupported")
        data = _png_bytes(image, self.policy, budget)
        if png_info(data, max_pixels=self.policy.max_image_pixels, check=budget.check) != plain(image.image):
            fail("NATIVE_PNG_MISMATCH", "PNG structure differs from decoded native samples")
        expected = dict(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        with staged_file_path(archive, output) as (_, target):
            for start in range(0, len(data), 65536):
                budget.check()
                target.write(data[start:start + 65536])
            target.seek(0)
            copied_size, digest = 0, hashlib.sha256()
            while chunk := target.read(65536):
                budget.check()
                copied_size += len(chunk)
                if copied_size > expected["size"]:
                    fail("NATIVE_PNG_COPY_MISMATCH", "Staged PNG exceeds its reviewed size")
                digest.update(chunk)
            if copied_size != expected["size"] or digest.hexdigest() != expected["sha256"]:
                fail("NATIVE_PNG_COPY_MISMATCH", "Staged PNG bytes differ from the reviewed encoding")
            if archive._fingerprint(budget.check) != plan.payload["source"]:
                fail("STALE_EXPORT_PLAN", "Source changed before PNG publication", category="unsupported")
            budget.check()
        native = plain(plan.payload["converter"]["native"])
        return dict(schema_version="1.0", kind="uspp-embedded-png", status="success", plan_id=plan.plan_id,
                    source=plain(plan.payload["source"]), resource_id=scope.resource_id, output=expected, image=native["image"],
                    color_space=None, alpha_mode="opaque" if native["opaque_samples"] else "straight", evaluated=False,
                    sample_sha256=native["samples"]["sha256"], diagnostics=[])
