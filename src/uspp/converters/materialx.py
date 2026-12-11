"""Texture-backed MaterialX Standard Surface subset, using the official library.

This constructs a declared target shader from evaluated images. It does not
translate the source shader or reproduce its procedural/editable graph.
"""
from dataclasses import asdict, dataclass
import hashlib
from pathlib import Path
from ..diagnostics import Diagnostic, fail
from ..models import plain
from .base import ExportPlan
from .texture_bundle import TextureBundleConverter


@dataclass(frozen=True)
class MaterialXSettings:
    uv_set: int = 0
    address_mode: str = "periodic"
    filter_type: str = "linear"

    def __post_init__(self):
        if type(self.uv_set) is not int or not 0 <= self.uv_set <= 7:
            raise ValueError("uv_set must be an explicitly selected index from 0 to 7")
        if self.address_mode not in ("periodic", "clamp", "mirror", "constant"):
            raise ValueError("unsupported MaterialX address mode")
        if self.filter_type not in ("closest", "linear", "cubic"):
            raise ValueError("unsupported MaterialX filter type")


def _runtime(check):
    try:
        import MaterialX as mx
    except ImportError:
        fail("MATERIALX_UNAVAILABLE", "Install the SDK materialx extra to validate and export this target", category="missing_resource")
    root = Path(mx.__file__).resolve().parent
    library = mx.createDocument()
    loaded = mx.loadLibraries(["libraries"], mx.FileSearchPath(str(root)), library)
    if not loaded or library.getNodeDef("ND_standard_surface_surfaceshader") is None:
        fail("MATERIALX_RESOURCE", "MaterialX standard libraries are unavailable", category="missing_resource")
    check()
    return mx, library


class MaterialXConverter(TextureBundleConverter):
    bundle_kind = "uspp-materialx-bundle"

    def __init__(self, *, settings=None, **kwargs):
        super().__init__(**kwargs)
        self.settings = settings or MaterialXSettings()
        if not isinstance(self.settings, MaterialXSettings):
            raise TypeError("settings must be MaterialXSettings")

    def capabilities(self):
        return dict(id="materialx", version="1.0", target="materialx-1.39-standard-surface-textures",
                    operations=["capabilities", "analyze", "convert"], output="directory",
                    required_channels=["base_color", "roughness", "metallic"],
                    optional_dependency="MaterialX>=1.39,<1.40", source_shader_translation=False,
                    target_settings=asdict(self.settings), working_color_space="lin_rec709",
                    target_shader="standard_surface", target_shader_version="1.0.1",
                    unmapped_shader_inputs="official_standard_surface_1.0.1_defaults",
                    visual_equivalence="not_claimed")


    def _document(self, mx, library, items, tiles):
        document = mx.createDocument()
        document.setDataLibrary(library)
        document.setColorSpace("lin_rec709")
        document.setAttribute("doc", "Selected evaluated texture scope; source shader and editable graphs are omitted.")
        uv = document.addNode("texcoord", "selected_uv", "vector2")
        uv.addInput("index", "integer").setValue(self.settings.uv_set)
        shader = document.addNode("standard_surface", "surface", "surfaceshader")
        shader.setVersionString("1.0.1")
        shader.addInput("base", "float").setValue(1.0)
        for channel, shader_input in (("base_color", "base_color"), ("roughness", "specular_roughness"), ("metallic", "metalness")):
            selected = [i for i in items if i["channel"] == channel]
            item = selected[0]
            component = item["interpretation"]["component"]
            color = channel == "base_color"
            scalar = item["image"]["color_type"] in (0, 4) and component in (None, "r")
            node_type = "color3" if color else "float" if scalar else "color4" if component == "a" else "vector3"
            node = document.addNode("image", channel + "_image", node_type)
            if tiles == [None]:
                filename = item["path"]
            else:
                filename = f"textures/{channel}.<UDIM>.png"
            file_input = node.addInput("file", "filename")
            file_input.setValue(filename, "filename")
            file_input.setColorSpace(item["interpretation"]["color_space"] if color else "none")
            node.addInput("texcoord", "vector2").setConnectedNode(uv)
            node.addInput("uaddressmode", "string").setValue(self.settings.address_mode)
            node.addInput("vaddressmode", "string").setValue(self.settings.address_mode)
            node.addInput("filtertype", "string").setValue(self.settings.filter_type)
            output = node
            if not color and not scalar:
                output = document.addNode("extract", channel + "_component", "float")
                output.addInput("in", node_type).setConnectedNode(node)
                output.addInput("index", "integer").setValue({"r": 0, "g": 1, "b": 2, "a": 3}[component])
            shader.addInput(shader_input, "color3" if color else "float").setConnectedNode(output)
        material = document.addNode("surfacematerial", "material", "material")
        material.addInput("surfaceshader", "surfaceshader").setConnectedNode(shader)
        if tiles != [None]:
            document.addGeomInfo("selected_tiles", "*").setGeomPropValue("udimset", [str(t) for t in tiles], "stringarray")
        return document

    def _analyze(self, archive, scope, provider, budget):
        plan, images = super()._analyze(archive, scope, provider, budget)
        body = plan.to_dict()
        body.pop("plan_id")
        diagnostics = body["diagnostics"]
        if set(scope.channels) != {"base_color", "roughness", "metallic"}:
            diagnostics.append(Diagnostic("MATERIALX_SUBSET", "This target requires exactly base_color, roughness, and metallic", category="unsupported").to_dict())
        for item in body["images"]:
            interp, info = item["interpretation"], item["image"]
            if item["channel"] == "base_color":
                if info["color_type"] not in (2, 6) or interp["color_space"] not in ("srgb_texture", "lin_rec709", "acescg", "lin_ap1", "lin_srgb"):
                    diagnostics.append(Diagnostic("MATERIALX_COLOR_INTERPRETATION", "Base color requires RGB data in a supported explicit color space", category="unsupported").to_dict())
            elif item["channel"] in ("roughness", "metallic"):
                if interp["color_space"] not in ("raw", "none"):
                    diagnostics.append(Diagnostic("MATERIALX_DATA_INTERPRETATION", "Scalar material data must explicitly declare raw/none interpretation", category="unsupported").to_dict())
                if info["color_type"] not in (0, 4) and interp["component"] not in ("r", "g", "b", "a"):
                    diagnostics.append(Diagnostic("MATERIALX_COMPONENT_UNKNOWN", "Multi-component scalar textures require an explicit component selection", category="unsupported").to_dict())
                if interp["component"] == "a" and not info["has_alpha"] or info["color_type"] in (0, 4) and interp["component"] in ("g", "b", "luminance"):
                    diagnostics.append(Diagnostic("MATERIALX_COMPONENT_INVALID", "Selected scalar component is absent or outside the supported mapping", category="unsupported").to_dict())
            if interp["alpha_mode"] != "opaque":
                diagnostics.append(Diagnostic("MATERIALX_ALPHA_SUBSET", "This target shader subset requires explicitly opaque textures", category="unsupported").to_dict())
            if scope.tiles != (None,):
                item["path"] = f"textures/{item['channel']}.{item['tile']}.png"
        # UDIM files share one node/interpretation for each channel.
        for channel in scope.channels:
            selected = [i for i in body["images"] if i["channel"] == channel]
            signatures = {(i["interpretation"]["color_space"], i["interpretation"]["alpha_mode"], i["interpretation"]["component"],
                           i["image"]["color_type"], i["image"]["bit_depth"]) for i in selected}
            if len(signatures) > 1:
                diagnostics.append(Diagnostic("MATERIALX_TILE_INTERPRETATION", "Tiles of a channel need one consistent image interpretation", category="unsupported").to_dict())
        try:
            mx, library = _runtime(budget.check)
            if not any(d["severity"] == "error" for d in diagnostics):
                document = self._document(mx, library, body["images"], list(scope.tiles))
                valid, message = document.validate()
                if not valid:
                    diagnostics.append(Diagnostic("MATERIALX_VALIDATION", message, category="unsupported").to_dict())
                else:
                    body["converter"]["document_sha256"] = hashlib.sha256(mx.writeToXmlString(document).encode("utf-8")).hexdigest()
        except Exception as exc:
            from ..diagnostics import USPPError
            if isinstance(exc, USPPError):
                if exc.diagnostic.category == "cancelled":
                    raise
                diagnostics.append(exc.diagnostic.to_dict())
            else:
                fail("MATERIALX_LIBRARY", "MaterialX could not construct/validate the declared subset", category="unsupported")
        validated = "document_sha256" in body["converter"]
        body["features"].extend([
            dict(feature="target_shader", disposition="approximated", evidence="Chosen Standard Surface 1.0.1 with explicit sampling; original shader is not translated"),
            dict(feature="base_color_roughness_metallic", disposition="translated" if validated else "blocked",
                 evidence="Image, selected component, color-space, and Standard Surface connections validated with the official library" if validated else "Target graph could not be validated; see diagnostics"),
        ])
        body["losses"].append("Source shader settings, blend behavior, geometry assignment, and unselected material channels are not reproduced; this uses the declared Standard Surface defaults and sampler settings.")
        body["status"] = "blocked" if any(d["severity"] == "error" for d in diagnostics) else "ready"
        return ExportPlan.create(body), images

    def _write_target(self, stage, manifest, budget):
        mx, library = _runtime(budget.check)
        document = self._document(mx, library, manifest["images"], manifest["scope"]["tiles"])
        data = mx.writeToXmlString(document).encode("utf-8")
        if hashlib.sha256(data).hexdigest() != manifest["converter"].get("document_sha256"):
            fail("STALE_EXPORT_PLAN", "MaterialX document changed since analysis", category="unsupported")
        if len(data) > self.policy.max_output_bytes:
            fail("EXPORT_OUTPUT_LIMIT", "MaterialX output exceeds policy", category="policy")
        path = stage / "material.mtlx"
        with path.open("xb") as target:
            target.write(data)
        # Read the actual serialized file, not only the in-memory graph.
        verified = mx.createDocument()
        mx.readFromXmlFile(verified, str(path))
        verified.setDataLibrary(library)
        valid, message = verified.validate()
        if not valid:
            fail("MATERIALX_VALIDATION", message, category="unsupported")
        manifest.update(material="material.mtlx", material_sha256=hashlib.sha256(data).hexdigest(),
                        material_validation=dict(library="MaterialX", version=mx.__version__, valid=True))
        budget.check()
        return len(data)
