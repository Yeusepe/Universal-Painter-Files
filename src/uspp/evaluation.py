"""Explicit evaluation-provider contract and lookup of already captured images.

This provider never launches an application or evaluates procedural content.
Interpretation overrides are caller assertions bound to exact capture hashes.
"""
from dataclasses import asdict, dataclass
import hashlib
from typing import Protocol
from ._documents import validate_document
from ._png import png_info
from .diagnostics import Diagnostic, USPPError
from .models import freeze, plain


_ALIASES = {"basecolor": "base_color", "basecolour": "base_color", "base": "base_color",
            "roughness": "roughness", "metallic": "metallic", "metalness": "metallic",
            "normal": "normal", "normalopengl": "normal", "normaldirectx": "normal", "height": "height"}


def channel_name(value):
    if not isinstance(value, str):
        return None
    name = "".join(c for c in value.lower() if c.isascii() and c.isalnum())
    return _ALIASES.get(name)


@dataclass(frozen=True)
class TextureScope:
    dataset: str
    material_index: int
    stack_index: int
    channels: tuple[str, ...]
    tiles: tuple[int | None, ...] = (None,)

    def __post_init__(self):
        validate_document(plain(asdict(self)), "export-plan.schema.json#/$defs/scope")
        for name in ("material_index", "stack_index"):
            object.__setattr__(self, name, int(getattr(self, name)))
        object.__setattr__(self, "channels", tuple(self.channels))
        object.__setattr__(self, "tiles", tuple(int(tile) if tile is not None else None for tile in self.tiles))

    def to_dict(self):
        return dict(dataset=self.dataset, material_index=self.material_index, stack_index=self.stack_index,
                    channels=list(self.channels), tiles=list(self.tiles))


@dataclass(frozen=True)
class ImageInterpretation:
    sha256: str
    color_space: str
    alpha_mode: str
    evidence: str
    normal_convention: str | None = None
    component: str | None = None

    def __post_init__(self):
        validate_document(self.to_dict(), "export-plan.schema.json#/$defs/image/properties/interpretation")
        if self.color_space.strip().lower() in ("unknown", "unspecified"):
            raise ValueError("unknown color interpretation cannot satisfy evaluated-image requests")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class EvaluatedImage:
    channel: str
    tile: int | None
    data: bytes
    interpretation: ImageInterpretation
    provenance: dict

    def __post_init__(self):
        object.__setattr__(self, "provenance", freeze(self.provenance))


@dataclass(frozen=True)
class Evaluation:
    images: tuple[EvaluatedImage, ...]
    diagnostics: tuple[Diagnostic, ...]


class EvaluationProvider(Protocol):
    def capabilities(self) -> dict: ...

    def evaluate(self, archive, document, scope, *, policy, check) -> Evaluation: ...


def scope_stack(document, scope):
    """Resolve a declared full-stack scope without inventing tile association."""
    selected = [s for s in document.texture_stacks if (s.dataset, s.material_index, s.stack_index) == (
        scope.dataset, scope.material_index, scope.stack_index)]
    if len(selected) != 1:
        return None, (Diagnostic("TEXTURE_SCOPE_UNKNOWN", "Selected material stack has no unambiguous source-graph mapping", category="unsupported"),)
    stack = selected[0]
    if stack.uses_uv_tiles is None:
        return None, (Diagnostic("TILE_SCOPE_UNKNOWN", "Source graph does not establish whether the material uses UV tiles", category="unsupported", dataset=scope.dataset),)
    if stack.uses_uv_tiles != (scope.tiles != (None,)):
        return None, (Diagnostic("TILE_SCOPE_MISMATCH", "Selected tiled/non-tiled scope disagrees with the source material", category="unsupported", dataset=scope.dataset),)
    return stack, ()


class CapturedImageProvider:
    """Use only full-stack captures associated with the selected source graph.

    Optional interpretations are supplied by the caller, keyed by archive member.
    They can establish image interpretation but cannot promote a local fallback
    to a complete stack, change its channel/tile, or invent missing pixels.
    """
    def __init__(self, interpretations=None):
        self.interpretations = freeze(dict(interpretations or {}))
        if any(not isinstance(k, str) or not isinstance(v, ImageInterpretation) for k, v in self.interpretations.items()):
            raise TypeError("interpretations must map member paths to ImageInterpretation values")

    def capabilities(self):
        return dict(id="uspp-captured-images", version="1.0", evaluates_procedurals=False,
                    launches_application=False, image_scope="full_stack_channel", interpretation="declared_with_evidence")

    def evaluate(self, archive, document, scope, *, policy, check):
        if len(scope.channels) * len(scope.tiles) > policy.max_images:
            return Evaluation((), (Diagnostic("IMAGE_COUNT_LIMIT", "Selected channel/tile combinations exceed image policy", category="policy"),))
        stack, problems = scope_stack(document, scope)
        if problems:
            return Evaluation((), problems)
        diagnostics, images = [], []
        if "raster_extraction" not in archive.capabilities:
            return Evaluation((), (Diagnostic("EVALUATION_REQUIRED", "No supported captured-image provider data is available", category="missing_resource"),))
        raster = plain(archive.read_json("raster/manifest.json")) if "raster/manifest.json" in archive._members else {}
        requests = {r["id"]: r for r in raster.get("requests", [])}
        assets = tuple(archive.iter_rasters())
        total = 0
        for channel in scope.channels:
            declared_channels = [c for c in stack.channels if c.semantic == channel]
            if len(declared_channels) != 1:
                diagnostics.append(Diagnostic("CHANNEL_MAPPING_UNKNOWN", f"Channel {channel} has no unique source-graph mapping", category="unsupported", dataset=scope.dataset))
                continue
            for tile in scope.tiles:
                check()
                matches = []
                for asset in assets:
                    item, req = asset.metadata, requests.get(asset.request_id)
                    if not req or req.get("scope") != "full_stack_channel" or req.get("dataset") != scope.dataset:
                        continue
                    if item.get("kind") != "full_stack_channel" or channel_name(item.get("channel")) != channel:
                        continue
                    if any(type(item.get(key)) is not int or item[key] != value for key, value in (
                            ("material_index", scope.material_index), ("stack_index", scope.stack_index))):
                        continue
                    # A missing tile stays unknown unless the caller explicitly selects
                    # the archive's non-tiled capture representation (tile=None).
                    if item.get("uv_tile") != tile or (tile is not None and type(item.get("uv_tile")) is not int):
                        continue
                    if any(req.get(key) is not None and (type(req[key]) is not int or req[key] != value) for key, value in (
                            ("material_index", scope.material_index), ("stack_index", scope.stack_index))):
                        continue
                    if req.get("stack_uid") is not None and (type(req["stack_uid"]) is not int or req["stack_uid"] != stack.stack.uid):
                        continue
                    if item.get("channel_type") is not None and (type(item["channel_type"]) is not int or item["channel_type"] != declared_channels[0].native_type):
                        continue
                    matches.append(asset)
                if len(matches) != 1:
                    code = "CAPTURE_AMBIGUOUS" if matches else "EVALUATION_REQUIRED"
                    diagnostics.append(Diagnostic(code, f"Need one evaluated full-stack {channel} image for tile {tile}", category="missing_resource", dataset=scope.dataset))
                    continue
                asset = matches[0]
                try:
                    mime = asset.metadata.get("mime")
                    if mime is not None and (not isinstance(mime, str) or mime.lower() != "image/png"):
                        raise USPPError("IMAGE_FORMAT_UNSUPPORTED", "Capture MIME declaration disagrees with the supported PNG subset", category="unsupported")
                    if len(images) >= policy.max_images:
                        raise USPPError("IMAGE_COUNT_LIMIT", "Evaluated-image count exceeds policy", category="policy")
                    info = archive._members.get(asset.archive_path)
                    if info is None or info.is_dir():
                        raise USPPError("MISSING_CAPTURE", "Selected evaluated-image payload is missing", category="missing_resource", member=asset.archive_path)
                    if info.file_size > policy.max_image_bytes or info.file_size > policy.max_total_image_bytes - total:
                        raise USPPError("IMAGE_BYTE_LIMIT", "Evaluated images exceed byte policy", category="policy", member=asset.archive_path)
                    with archive.open_member(asset.archive_path) as source:
                        parts, size = [], 0
                        while chunk := source.read(min(1024**2, archive.policy.max_read_bytes)):
                            check()
                            size += len(chunk)
                            if size > policy.max_image_bytes or size > policy.max_total_image_bytes - total:
                                raise USPPError("IMAGE_BYTE_LIMIT", "Evaluated images exceed byte policy", category="policy")
                            parts.append(chunk)
                    raw = b"".join(parts)
                    total += len(raw)
                    sha = hashlib.sha256(raw).hexdigest()
                    if asset.sha256 and asset.sha256 != sha or asset.size is not None and asset.size != len(raw):
                        raise USPPError("CAPTURE_HASH_MISMATCH", "Captured image does not match its declared bytes")
                    interpretation = self.interpretations.get(asset.archive_path)
                    if interpretation is None:
                        declared = asset.metadata.get("interpretation")
                        if declared:
                            interpretation = ImageInterpretation(**plain(declared))
                    if interpretation is None:
                        raise USPPError("IMAGE_INTERPRETATION_UNKNOWN", "Image color/alpha interpretation and evidence must be supplied explicitly", category="unsupported")
                    if interpretation.sha256 != sha:
                        raise USPPError("IMAGE_INTERPRETATION_STALE", "Image interpretation is bound to different capture bytes", category="unsupported")
                    if channel == "normal" and interpretation.normal_convention is None:
                        raise USPPError("NORMAL_CONVENTION_UNKNOWN", "Normal map orientation must be explicitly established", category="unsupported")
                    image_info = png_info(raw, max_pixels=policy.max_image_pixels, check=check)
                    if not image_info["has_alpha"] and interpretation.alpha_mode != "opaque":
                        raise USPPError("ALPHA_INTERPRETATION_INVALID", "Image has no alpha channel", category="unsupported")
                    images.append(EvaluatedImage(channel, tile, raw, interpretation, dict(
                        member=asset.archive_path, request_id=asset.request_id, source_scope=req["scope"],
                        dataset=scope.dataset, material_id=stack.material.id, stack_id=stack.stack.id,
                        material_uid=stack.material.uid, stack_uid=stack.stack.uid,
                        interpretation_source="caller" if asset.archive_path in self.interpretations else "archive_declaration")))
                except (TypeError, ValueError) as exc:
                    diagnostics.append(Diagnostic("IMAGE_INTERPRETATION_INVALID", str(exc), category="unsupported", member=asset.archive_path))
                except USPPError as exc:
                    if exc.diagnostic.category == "cancelled":
                        raise
                    diagnostics.append(exc.diagnostic)
        return Evaluation(tuple(images), tuple(diagnostics))
