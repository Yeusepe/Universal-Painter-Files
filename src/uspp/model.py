"""What Painter's stored types mean: a kind, and plain names for the fields we understand.

Each name is the path to a stored field. Anything not listed is still available
through the node's stored fields.
"""
_LAYER = dict(name="label", enabled="enabled", opacity="opacity", channels="channelTypes", actions="actions.items",
              mask="maskActions.items", mask_enabled="maskEnabled", mask_initial="maskInitial", blending="perChannelBlending")
_PAINT = dict(name="label", enabled="enabled", opacity="opacity", channels="channelTypes", strokes="strokes", strokes_3d="strokes3D",
              colors="sourceColor", transparency="sourceTransparent", stencil="sourceStencil", brush="brush")
_ACTION = dict(name="label", enabled="enabled", opacity="opacity", channels="channelTypes", blending="perChannelBlending")

TYPES = {
    "DataDocument": ("document", dict(texture_sets="materials")),
    "DataMaterial": ("texture_set", dict(name="sceneMaterialName", enabled="enabled", stacks="stacks", uses_uv_tiles="useUVTiles",
                                         resolution_log2="resolutionLog2", uv_tiles="uvTiles")),
    "DataMaterialStack": ("material_stack", dict(name="label", layers="stack.items", channels="channels")),
    "DataChannel": ("channel", dict(channels="type")),
    "DataLayerColor": ("layer", _LAYER),
    "DataLayerGroup": ("group", dict(_LAYER, layers="subStack.items")),
    "DataActionFill": ("fill", dict(_ACTION, sources="sources", transform="uvTransformation", projection="projection")),
    "DataActionGroup": ("action_group", dict(_ACTION, actions="subStack.items")),
    "DataActionFilterProcedural": ("filter", dict(_ACTION, resource="procedural.urlToSbsRes", inputs="inputs")),
    "DataActionPaint": ("paint", _PAINT),
    "DataActionErase": ("erase", _PAINT),
    "DataActionEraser": ("erase", _PAINT),
    "DataActionSmudge": ("smudge", _ACTION),
    "DataActionDecal": ("decal", _ACTION),
    "DataStroke": ("stroke", dict(points="points")),
    "DataStroke3D": ("stroke", dict(points="points")),
    "DataSourceUniform": ("uniform", dict(channels="channelTypes", color="color")),
    "DataSourceBitmap": ("bitmap", dict(channels="channelTypes", resource="bitmap.urlToBitmapRes")),
    "DataSourceProcedural": ("procedural_source", dict(channels="channelTypes", resource="procedural.urlToSbsRes")),
    "Data2DTransformation": ("transform_2d", dict(scale="scaleFactors", translation="translation", rotation="rotation",
                                                  scale_mode="scaleMode")),
    # Types that name a stored or external resource themselves.
    "DataBitmap": ("image", dict(resource="urlToBitmapRes")),
    "DataProcedural": ("procedural", dict(resource="urlToSbsRes")),
    "DataAdditionalMap": ("mesh_map", dict(resource="urlToBitmapRes")),
    "SettingsAdditionalMap": ("mesh_map", dict(resource="resourceImageUrl")),
    "SettingsMaterial": ("environment", dict(resource="cubemapUrl")),
    "ShaderData": ("shader", dict(resource="shaderUrl")),
    "MdlData": ("mdl", dict(resource="mdlPath")),
    "DataColorProfileParameters": ("color_lut", dict(resource="lutURL")),
}
REFERENCES = [name for name, (_, known) in TYPES.items() if "." not in known.get("resource", ".")]
CHANNELS = {0: "base_color", 1: "height", 7: "roughness", 13: "metallic", 22: "normal"}


def of_kind(*kinds):
    return [name for name, (kind, _) in TYPES.items() if kind in kinds]


def channels(code, value):
    """Channel names (or numbers, when unnamed) from a stored number, 64-bit mask or 128-bit mask."""
    if code == 9:
        numbers = [value]
    else:
        value = int.from_bytes(bytes(value), "little") if code == 22 and not isinstance(value, int) else value
        numbers = [bit for bit in range(value.bit_length()) if value >> bit & 1]
        if code == 21:  # The 64-bit mask keeps user channels 64-71 in bits 14-21.
            numbers = [bit + 50 if 14 <= bit < 22 else bit for bit in numbers]
    return [CHANNELS.get(number, number) for number in sorted(numbers)]
