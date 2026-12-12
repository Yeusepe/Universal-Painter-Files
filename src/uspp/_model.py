"""What Painter's stored types mean. Unlisted types stay available as plain nodes."""
from .errors import fail

KINDS = {
    "DataDocument": "document", "DataMaterial": "texture_set", "DataMaterialStack": "material_stack",
    "DataLayerColor": "layer", "DataLayerGroup": "group", "DataStackLayers": "layer_stack",
    "DataStackActions": "action_stack", "DataChannel": "channel", "DataBitmap": "image_reference",
    "DataStroke": "stroke", "DataStroke3D": "stroke", "DataStrokeKey": "stroke_sample", "DataStroke3DKey": "stroke_sample",
    "DataActionFill": "fill", "DataActionPaint": "paint", "DataActionErase": "erase", "DataActionEraser": "erase",
    "DataActionSmudge": "smudge", "DataActionDecal": "decal", "DataActionGroup": "action_group",
    "DataActionFilterProcedural": "filter", "DataSourceUniform": "uniform", "DataSourceBitmap": "bitmap",
    "DataSourceProcedural": "procedural_source", "DataProcedural": "procedural", "DataBlending": "blending",
    "Data2DTransformation": "transform_2d", "DataBrush": "brush",
}
LAYERS = ("DataLayerColor", "DataLayerGroup")
STROKES = ("DataStroke", "DataStroke3D")
CHANNELS = {0: "base_color", 1: "height", 7: "roughness", 13: "metallic", 22: "normal"}

_LAYER = dict(actions=("actions", "items"), mask=("maskActions",), mask_actions=("maskActions", "items"),
              blending=("perChannelBlending",))
_PAINT = dict(strokes=("strokes",), strokes_3d=("strokes3D",), color_sources=("sourceColor",),
              transparent_sources=("sourceTransparent",), stencil=("sourceStencil",), brush=("brush",))
# Relation name -> stored field path, per type.
RELATIONS = {
    "DataDocument": dict(texture_sets=("materials",)),
    "DataMaterial": dict(stacks=("stacks",)),
    "DataMaterialStack": dict(layers=("stack", "items"), channels=("channels",)),
    "DataStackLayers": dict(layers=("items",)),
    "DataStackActions": dict(actions=("items",)),
    "DataLayerColor": _LAYER,
    "DataLayerGroup": dict(_LAYER, layers=("subStack", "items")),
    "DataActionFill": dict(sources=("sources",), transform=("uvTransformation",), blending=("perChannelBlending",)),
    "DataActionGroup": dict(actions=("subStack", "items"), blending=("perChannelBlending",)),
    "DataActionPaint": _PAINT, "DataActionEraser": _PAINT, "DataActionErase": _PAINT,
    "DataActionFilterProcedural": dict(resource=("procedural",), inputs=("inputs",), blending=("perChannelBlending",)),
    "DataSourceBitmap": dict(resource=("bitmap",)),
    "DataSourceProcedural": dict(resource=("procedural",)),
}
# Fields that name an external or embedded resource: (type, field) -> what it is.
RESOURCE_FIELDS = {
    ("DataBitmap", "urlToBitmapRes"): "image", ("DataAdditionalMap", "urlToBitmapRes"): "mesh_map",
    ("DataProcedural", "urlToSbsRes"): "procedural", ("SettingsAdditionalMap", "resourceImageUrl"): "mesh_map",
    ("SettingsMaterial", "cubemapUrl"): "environment", ("ShaderData", "shaderUrl"): "shader",
    ("MdlData", "mdlPath"): "mdl", ("DataColorProfileParameters", "lutURL"): "color_lut",
}


def related(node, role):
    path = RELATIONS.get(node.native_type, {}).get(role)
    if path is None:
        raise ValueError(f"{node.native_type} has no {role!r} relation")
    value = node
    for name in path:
        if value is None:
            return None
        if not hasattr(value, "get"):
            fail("RELATION_UNSUPPORTED", "Relation has an uninterpreted representation", category="unsupported", dataset=node.dataset)
        value = value.get(name, None)
    return value


def _legacy_index(bit):
    """64-bit masks store user channels 64-71 in bits 14-21."""
    return bit + 50 if 14 <= bit < 22 else bit


def channels(node, available=None):
    """Channel numbers a node applies to, or None when the stored form is not understood."""
    name = "type" if node.native_type == "DataChannel" else "channelTypes"
    code, value = node.type_code(name), node.get(name, None)
    if code == 22 and hasattr(value, "__bytes__"):
        value = int.from_bytes(bytes(value), "little")
    if type(value) is not int or value < 0:
        return None
    if name == "type":
        if code == 9:
            return [value]
        return [_legacy_index(value.bit_length() - 1)] if code == 21 and value.bit_count() == 1 else None
    if code not in (21, 22):
        return None
    result = [_legacy_index(bit) if code == 21 else bit for bit in range(value.bit_length()) if value >> bit & 1]
    if available is not None:
        declared = [number for channel in available for number in channels(channel) or ()]
        return [number for number in declared if number in result]
    return result


def resource_identifier(node):
    bitmap = related(node, "resource") if node.native_type == "DataSourceBitmap" else node
    return bitmap.get("urlToBitmapRes", None) if getattr(bitmap, "native_type", None) == "DataBitmap" else None


_VIEWS = {
    "layer": dict(mask_enabled="maskEnabled", mask_initial="maskInitial"),
    "uniform": dict(color="color"),
    "fill": dict(projection="projection"),
    "transform_2d": dict(scale="scaleFactors", translation="translation", rotation_radians="rotation", scale_mode="scaleMode",
                         physical_size="scalePhysicalSize", physical_size_bound="physicalSizeBoundedByScaleFactors"),
    "texture_set": dict(uses_uv_tiles="useUVTiles", resolution_log2="resolutionLog2", uv_tiles="uvTiles"),
}
_VIEWS["group"] = _VIEWS["layer"]


def view(node, stack=None):
    """The understood facts about a node as a dict; stored values, not evaluated appearance."""
    numbers = channels(node, stack.channels if stack is not None else None)
    result = dict(id=node.id, kind=node.kind, name=node.name, enabled=node.get("enabled", None), opacity=node.get("opacity", None),
                  channels=None if numbers is None else [dict(number=n, name=CHANNELS.get(n)) for n in numbers],
                  relations={name: related(node, name) for name in RELATIONS.get(node.native_type, {})})
    result.update({key: node.get(field, None) for key, field in _VIEWS.get(node.kind, {}).items()})
    if node.kind in ("bitmap", "image_reference"):
        result["resource_identifier"] = resource_identifier(node)
    return result
