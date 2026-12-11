"""Source-bound evaluated-image interchange; file lookup never launches an app."""
from dataclasses import dataclass
import hashlib
import io
from ._png import png_info
from ._documents import canonical, load_document, validate_document
from .diagnostics import Diagnostic, USPPError, fail
from .evaluation import EvaluatedImage, Evaluation, ImageInterpretation, TextureScope, scope_stack
from .exporters import _write_json, staged_file
from .models import DecodePolicy, ExportBudget, ExportPolicy, freeze, plain
from .resources import FileResourceResolver


def _graph(document, scope):
    stack, problems = scope_stack(document, scope)
    if problems:
        d = problems[0]
        raise USPPError(d.code, d.message, category=d.category, dataset=d.dataset)
    if stack.material.uid is None or stack.stack.uid is None:
        fail("EVALUATION_GRAPH_ID_UNKNOWN", "Evaluated-image interchange requires explicit material and stack identifiers", category="unsupported")
    streams = [s for s in document.streams if s.dataset == scope.dataset and s.status == "decoded"]
    if len(streams) != 1:
        fail("EVALUATION_GRAPH_UNKNOWN", "Selected graph has no unique decoded source stream", category="unsupported")
    return stack, dict(dataset_sha256=streams[0].source_sha256, material_uid=stack.material.uid, stack_uid=stack.stack.uid)


@dataclass(frozen=True)
class EvaluationBundle:
    payload: dict

    def __post_init__(self):
        try:
            value = plain(self.payload)
            validate_document(value, "evaluated-images.schema.json", "EVALUATION_BUNDLE_INVALID")
            scope = TextureScope(**value["scope"])
            seen = set()
            for item in value["images"]:
                if item["channel"] not in scope.channels or item["tile"] not in scope.tiles:
                    raise ValueError("image lies outside the declared scope")
                key = (item["channel"], item["tile"])
                if key in seen:
                    raise ValueError("ambiguous images for the same channel/tile")
                seen.add(key)
                ImageInterpretation(**item["interpretation"])
            complete = len(seen) == len(scope.channels) * len(scope.tiles)
            if value["status"] != ("complete" if complete else "partial"):
                raise ValueError("bundle status disagrees with image coverage")
            if len(canonical(value)) > 16 * 1024**2:
                raise ValueError("evaluation bundle exceeds 16 MiB")
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise USPPError("EVALUATION_BUNDLE_INVALID", str(exc)) from exc
        object.__setattr__(self, "payload", freeze(value))

    @classmethod
    def from_dict(cls, value):
        return cls(value)

    @classmethod
    def create(cls, archive, scope, images, *, producer, decode_policy=None, cancel=None):
        from .semantic import inspect_semantics
        if not isinstance(scope, TextureScope):
            raise TypeError("scope must be TextureScope")
        budget = ExportBudget(ExportPolicy(), cancel)
        source = archive._fingerprint(budget.check)
        document = inspect_semantics(archive, dataset_paths=(scope.dataset,), policy=decode_policy or DecodePolicy(), cancel=cancel)
        if any(d.severity == "error" for d in document.diagnostics):
            fail("EVALUATION_GRAPH_INVALID", "Source graph has unresolved inspection diagnostics", category="unsupported")
        _, graph = _graph(document, scope)
        images = plain(images)
        if not isinstance(images, list):
            raise TypeError("images must be a list of image descriptors")
        body = dict(schema_version="1.0", kind="uspp-evaluated-images", status="complete" if len(images) == len(scope.channels) * len(scope.tiles) else "partial",
                    source=source, scope=scope.to_dict(), graph=graph, producer=plain(producer), images=images, coverage="full_stack_channels")
        result = cls(body)
        if archive._fingerprint(budget.check) != source:
            fail("SOURCE_CHANGED", "Source changed while binding evaluated images", category="unsupported")
        return result

    @classmethod
    def load(cls, path):
        return cls.from_dict(load_document(path))

    def save(self, path):
        with staged_file(None, path) as target:
            _write_json(target, self.to_dict(), 16 * 1024**2)

    def to_dict(self):
        return plain(self.payload)


class EvaluationBundleProvider:
    """Use explicitly supplied evaluated images; producer claims stay unverified."""
    def __init__(self, bundle, resolver):
        if not isinstance(bundle, EvaluationBundle) or not isinstance(resolver, FileResourceResolver):
            raise TypeError("bundle and resolver must be EvaluationBundle and FileResourceResolver")
        self.bundle = bundle
        self.resolver = resolver

    def capabilities(self):
        return dict(id="uspp-evaluation-bundle", version="1.0", evaluates_procedurals=False, launches_application=False,
                    manifest_sha256=hashlib.sha256(canonical(self.bundle.to_dict())).hexdigest(),
                    resolver=self.resolver.capabilities(),
                    image_scope="full_stack_channel", producer_verified=False)

    def evaluate(self, archive, document, scope, *, policy, check):

        check()
        if len(scope.channels) * len(scope.tiles) > policy.max_images:
            return Evaluation((), (Diagnostic("IMAGE_COUNT_LIMIT", "Selected image count exceeds export policy", category="policy"),))
        body = self.bundle.to_dict()
        try:
            if archive._fingerprint(check) != body["source"]:
                fail("EVALUATION_SOURCE_MISMATCH", "Image bundle is bound to different source archive bytes", category="unsupported")
            stack, graph = _graph(document, scope)
            if graph != body["graph"]:
                fail("EVALUATION_GRAPH_MISMATCH", "Image bundle is bound to a different native graph", category="unsupported")
            declared = TextureScope(**body["scope"])
            if (scope.dataset, scope.material_index, scope.stack_index) != (declared.dataset, declared.material_index, declared.stack_index) or not set(scope.channels) <= set(declared.channels) or not set(scope.tiles) <= set(declared.tiles):
                fail("EVALUATION_SCOPE_MISMATCH", "Selected export is outside the image bundle's declared scope", category="unsupported")
        except USPPError as exc:
            if exc.diagnostic.category == "cancelled":
                raise
            return Evaluation((), (exc.diagnostic,))
        available = {(item["channel"], item["tile"]): item for item in body["images"]}
        images, diagnostics, total = [], [], 0
        for channel in scope.channels:
            if len([c for c in stack.channels if c.semantic == channel]) != 1:
                diagnostics.append(Diagnostic("CHANNEL_MAPPING_UNKNOWN", f"Channel {channel} has no unique native mapping", category="unsupported", dataset=scope.dataset))
                continue
            for tile in scope.tiles:
                check()
                item = available.get((channel, tile))
                if item is None:
                    diagnostics.append(Diagnostic("EVALUATION_REQUIRED", f"Missing evaluated {channel} image for tile {tile}", category="missing_resource"))
                    continue
                try:
                    interpretation = ImageInterpretation(**item["interpretation"])
                    if item["size"] > min(policy.max_image_bytes, policy.max_total_image_bytes - total):
                        fail("IMAGE_BYTE_LIMIT", "Evaluated-image bytes exceed export policy", category="policy")
                    expected = dict(id=item["resource_id"], size=item["size"], sha256=interpretation.sha256)
                    # Failed/invalid input attempts still consume the aggregate read budget.
                    total += item["size"]
                    with self.resolver.open(item["resource_id"], expected=expected, limit=item["size"], check=check) as source:
                        target = io.BytesIO()
                        while chunk := source.read(self.resolver.policy.max_read_bytes):
                            target.write(chunk)
                        raw = target.getvalue()
                    info = png_info(raw, max_pixels=policy.max_image_pixels, check=check)
                    if not info["has_alpha"] and interpretation.alpha_mode != "opaque":
                        fail("ALPHA_INTERPRETATION_INVALID", "Image has no alpha channel", category="unsupported")
                    if channel == "normal" and interpretation.normal_convention is None:
                        fail("NORMAL_CONVENTION_UNKNOWN", "Normal-map orientation must be supplied", category="unsupported")
                    images.append(EvaluatedImage(channel, tile, raw, interpretation, dict(
                        resource=expected, source=body["source"], dataset=scope.dataset,
                        material_id=stack.material.id, stack_id=stack.stack.id, material_uid=stack.material.uid,
                        stack_uid=stack.stack.uid, evaluation_scope="full_stack_channel", association="caller_supplied_source_bound",
                        producer=body["producer"], producer_verified=False)))
                except USPPError as exc:
                    if exc.diagnostic.category == "cancelled":
                        raise
                    diagnostics.append(exc.diagnostic)
        return Evaluation(tuple(images), tuple(diagnostics))
