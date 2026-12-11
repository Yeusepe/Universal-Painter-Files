"""A selected-scope texture bundle; images are preserved, never synthesized."""
from dataclasses import asdict
import hashlib
from .._png import png_info
from ..diagnostics import Diagnostic, USPPError, fail
from ..evaluation import CapturedImageProvider, EvaluatedImage, Evaluation, ImageInterpretation, TextureScope
from ..exporters import _write_json, staged_directory
from ..models import DecodePolicy, plain, ExportBudget, ExportPolicy
from ..semantic import inspect_semantics
from .base import ExportPlan


class TextureBundleConverter:
    bundle_kind = "uspp-texture-bundle"
    def __init__(self, *, policy=None, decode_policy=None):
        self.policy = policy or ExportPolicy()
        self.decode_policy = decode_policy or DecodePolicy()
        if not isinstance(self.policy, ExportPolicy) or not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("converter policies must be ExportPolicy and DecodePolicy")

    def capabilities(self):
        return dict(id="texture-bundle", version="1.0", target="uspp-texture-bundle-1.0",
                    image_formats=["png-8-16-noninterlaced"], output="directory",
                    operations=["capabilities", "analyze", "convert"],
                    native_graphs=False, evaluation="explicit_provider", visual_equivalence="not_claimed")


    def _analyze(self, archive, scope, provider, budget):
        archive._ensure_supported()
        budget.check()
        source = archive._fingerprint(budget.check)
        document = inspect_semantics(archive, dataset_paths=(scope.dataset,), policy=self.decode_policy, cancel=budget.cancel)
        diagnostics = list(document.diagnostics)
        budget.check()
        requested_count = len(scope.channels) * len(scope.tiles)
        if requested_count > self.policy.max_images:
            evaluated = Evaluation((), (Diagnostic("IMAGE_COUNT_LIMIT", "Selected channel/tile combinations exceed image policy", category="policy"),))
        else:
            evaluated = provider.evaluate(archive, document, scope, policy=self.policy, check=budget.check)
        diagnostics.extend(evaluated.diagnostics)
        images, raw_images, seen, total = [], [], set(), 0
        for image in evaluated.images:
            budget.check()
            if not isinstance(image, EvaluatedImage) or not isinstance(image.data, bytes) or not isinstance(image.interpretation, ImageInterpretation):
                fail("EVALUATOR_CONTRACT", "Provider must return immutable evaluated images", category="unsupported")
            key = (image.channel, image.tile)
            if image.channel not in scope.channels or image.tile not in scope.tiles or key in seen:
                diagnostics.append(Diagnostic("EVALUATOR_SCOPE", "Provider returned an ambiguous or unrequested image", category="unsupported"))
                continue
            seen.add(key)
            total += len(image.data)
            if len(seen) > self.policy.max_images or len(image.data) > self.policy.max_image_bytes or total > self.policy.max_total_image_bytes:
                fail("IMAGE_BYTE_LIMIT", "Provider results exceed export policy", category="policy")
            sha = hashlib.sha256(image.data).hexdigest()
            if image.interpretation.sha256 != sha:
                diagnostics.append(Diagnostic("EVALUATOR_HASH", "Evaluated image bytes disagree with their interpretation binding", category="unsupported"))
                continue
            try:
                info = png_info(image.data, max_pixels=self.policy.max_image_pixels, check=budget.check)
            except USPPError as exc:
                if exc.diagnostic.category == "cancelled":
                    raise
                diagnostics.append(exc.diagnostic)
                continue
            if image.channel == "normal" and image.interpretation.normal_convention is None:
                diagnostics.append(Diagnostic("NORMAL_CONVENTION_UNKNOWN", "Normal-map convention must be established", category="unsupported"))
            if not info["has_alpha"] and image.interpretation.alpha_mode != "opaque":
                diagnostics.append(Diagnostic("ALPHA_INTERPRETATION_INVALID", "Image has no alpha channel", category="unsupported"))
            tile_name = "single" if image.tile is None else str(image.tile)
            images.append(dict(channel=image.channel, tile=image.tile, sha256=sha, size=len(image.data),
                               path=f"textures/{image.channel}.{tile_name}.{sha}.png", image=info,
                               interpretation=image.interpretation.to_dict(), provenance=plain(image.provenance)))
            raw_images.append(image)
        wanted = {(c, t) for c in scope.channels for t in scope.tiles} if requested_count <= self.policy.max_images else set()
        if requested_count <= self.policy.max_images and (seen != wanted or len(images) != len(wanted)):
            diagnostics.append(Diagnostic("EVALUATION_INCOMPLETE", "Evaluated images do not cover every selected channel and tile", category="missing_resource"))
        if archive._fingerprint(budget.check) != source:
            fail("SOURCE_CHANGED", "Source changed during export analysis", category="unsupported")
        features = [dict(feature="evaluated_channel_images", disposition="preserved",
                         evidence="Exact image hashes and declared scope/interpretation; no visual comparison"),
                    dict(feature="image_references", disposition="translated", evidence="Relative bundle paths with source provenance"),
                    dict(feature="native_editable_graph", disposition="omitted", evidence="Texture bundle contains evaluated pixels, not editable native operations")]
        if any(d.severity == "error" for d in diagnostics):
            features.append(dict(feature="selected_export_scope", disposition="blocked", evidence="See diagnostic codes"))
        plan = ExportPlan.create(dict(schema_version="1.0", kind="uspp-export-plan",
            converter=dict(**self.capabilities()), provider=provider.capabilities(),
            source=source, scope=scope.to_dict(), policies=dict(export=asdict(self.policy), decode=asdict(self.decode_policy), archive=asdict(archive.policy)),
            features=features, losses=[],
            diagnostics=[d.to_dict() for d in diagnostics], images=images,
            status="blocked" if any(d.severity == "error" for d in diagnostics) else "ready"))
        return plan, raw_images

    def analyze(self, archive, scope, *, provider=None, cancel=None):
        if not isinstance(scope, TextureScope):
            raise TypeError("scope must be TextureScope")
        plan, _ = self._analyze(archive, scope, provider or CapturedImageProvider(), ExportBudget(self.policy, cancel))
        return plan

    def _write_target(self, stage, manifest, budget):
        return 0

    def convert(self, archive, plan, output, *, provider=None, allow_lossy=False, cancel=None):
        if not isinstance(plan, ExportPlan):
            raise TypeError("plan must be ExportPlan")
        if plan.payload["converter"]["id"] != self.capabilities()["id"]:
            fail("EXPORT_PLAN_INVALID", "Plan belongs to another converter", category="unsupported")
        if plan.blocked:
            fail("EXPORT_BLOCKED", "Export plan has unresolved blockers", category="unsupported")
        if plan.losses and not allow_lossy:
            fail("LOSS_APPROVAL_REQUIRED", "Explicit approval of the export plan's losses is required", category="unsupported")
        budget = ExportBudget(self.policy, cancel)
        try:
            scope = TextureScope(**plain(plan.payload["scope"]))
        except (TypeError, ValueError) as exc:
            raise USPPError("EXPORT_PLAN_INVALID", "Plan has an invalid texture scope") from exc
        fresh, images = self._analyze(archive, scope, provider or CapturedImageProvider(), budget)
        if fresh.plan_id != plan.plan_id:
            fail("STALE_EXPORT_PLAN", "Source, policies, implementation, provider, or evaluated content changed; re-plan", category="unsupported")
        manifest = dict(schema_version="1.0", kind=self.bundle_kind, plan_id=plan.plan_id,
                        source=plain(plan.payload["source"]), scope=scope.to_dict(),
                        converter=plain(plan.payload["converter"]), provider=plain(plan.payload["provider"]),
                        images=plain(plan.payload["images"]), features=plain(plan.payload["features"]),
                        coverage="explicit_selected_channels_and_tiles", native_graphs="omitted",
                        visual_comparison="not_performed", diagnostics=[])
        with staged_directory(archive, output) as stage:
            total = 0
            for item, image in zip(manifest["images"], images):
                budget.check()
                path = stage / item["path"]
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as target:
                    for offset in range(0, len(image.data), 1024**2):
                        budget.check()
                        target.write(image.data[offset:offset + 1024**2])
                total += len(image.data)
                if total >= self.policy.max_output_bytes:
                    fail("EXPORT_OUTPUT_LIMIT", "Texture bundle exceeds output policy", category="policy")
            total += self._write_target(stage, manifest, budget)
            if total >= self.policy.max_output_bytes:
                fail("EXPORT_OUTPUT_LIMIT", "Texture bundle exceeds output policy", category="policy")
            with (stage / "bundle.json").open("xb") as target:
                _write_json(target, manifest, min(archive.policy.max_export_bytes, self.policy.max_output_bytes - total))
            if archive._fingerprint(budget.check) != plan.payload["source"]:
                fail("STALE_EXPORT_PLAN", "Source changed before export commit", category="unsupported")
            budget.check()
        return dict(status="success", plan_id=plan.plan_id, image_count=len(images), manifest="bundle.json",
                    material=manifest.get("material"),
                    coverage=manifest["coverage"], visual_comparison="not_performed", diagnostics=[])
