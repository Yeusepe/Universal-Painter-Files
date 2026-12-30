"""How the objects of a project change when they move one Painter version down.

The profiles say most of it. The functions here hold what a data file cannot say.
"""
from functools import cache, partial
import struct
from urllib.parse import parse_qs, urlsplit

import numpy as np

from .channels import MASK, WIDE_MASK, legacy_channel, narrow_mask
from .hbo import ARRAYS, INLINE_SIZES, OBJECTS, REGISTRY_SIZES, STRING, Field, Object, family

# An object cannot stand without these, so it goes when they do.
NEEDED = {"DataProceduralInputsSource.source", "DataActionGroup.subStack", "BakingDefinitionTemplate.parameters",
          "DataActionFill.sources", "DataActionPaint.strokes3D", "DataActionEraser.strokes3D",
          "DataActionSmudge.strokes3D", "DataStackActions.items"}


@cache
def concerns(step, shape):
    """Whether a step can change objects with these fields. Most steps leave most objects as they are."""
    type, members = shape
    names, known = [name for name, _ in members], step.schema.get(type)
    return (known is None or names != [name for name in known if name in names]
            or type in step.fields or type in step.type_rename or type in SPECIAL or type.startswith("DataAction")
            or not step.blacklist.isdisjoint([type, *names, *(f"{type}.{name}" for name in names)])
            or any(code in step.primitive_retype for _, code in members)
            or any(name not in names for name in step.defaults.get(type, ())))


def _concerned(root, step):
    wanted = partial(concerns, step)
    return [obj for obj, _ in family(root, wanted) if wanted(obj.shape)]


def convert(root, step, lost_items):
    """Rename and rewrite everything the target stores in another way."""
    for obj in reversed(_concerned(root, step)):  # Objects inside others come first.
        changes = step.fields.get(obj.type, {})
        if changes.get("projectionMatrix", {}).get("field_value_transform") == {"op": "legacy_decal_projection"}:
            _legacy_decal(obj)
        for field in list(obj.fields):
            if rules := changes.get(field.name):
                _convert_field(obj, field, rules, step, lost_items)
        if obj.type in SPECIAL:
            SPECIAL[obj.type](obj, step)
        if obj.type.startswith("DataAction"):
            _all_channels(obj)
        obj.type = step.type_rename.get(obj.type, obj.type)
        for field in obj.fields:
            if field.code in step.primitive_retype:
                _retype(field, step.primitive_retype[field.code], step)


def _retype(field, code, step):
    if code not in (sizes := REGISTRY_SIZES if step.registry else INLINE_SIZES):
        raise ValueError(f"Unknown target primitive width for code {code}")
    if (field.code, code) == (WIDE_MASK, MASK):
        field.value = narrow_mask(field.value)
    else:
        field.value = field.value[:sizes[code]].ljust(sizes[code], b"\0")
    field.code = code


def _convert_field(obj, field, rules, step, lost_items):
    meaning = rules.get("field_value_transform", {})
    if meaning and meaning["op"] not in ("channel_enum_to_legacy_bitmask", "channel_variant_to_legacy_bitmask", "legacy_decal_projection"):
        raise ValueError(f"Unknown rule for {obj.type}.{field.name}: {meaning['op']}")
    if meaning.get("op") == "channel_enum_to_legacy_bitmask" and field.code != meaning["code"]:
        channel = legacy_channel(field.number)
        field.value = (1 << channel if channel < 64 else 0).to_bytes(8, "little")
        field.code = meaning["code"]
    if meaning.get("op") == "channel_variant_to_legacy_bitmask":
        _legacy_export_channel(obj, field, meaning["channel_map"])
    if "field_retype" in rules:
        _retype(field, rules["field_retype"], step)
    kind = rules.get("field_rekind")
    if kind == "array" and field.code in OBJECTS:
        field.code, field.value = 19, [field.value]
    elif kind == "object" and field.code in ARRAYS:
        if any(isinstance(item, Field) for item in field.value):
            raise ValueError(f"Cannot turn {obj.type}.{field.name} into one object: expected an object array")
        if len(field.value) > 1:
            lost_items[f"{obj.type}.{field.name}"] += len(field.value) - 1
        field.code, field.value = 18, field.value[0] if field.value else None
    field.name = rules.get("field_rename", field.name)


def _legacy_export_channel(obj, field, channels):
    """Export presets name a channel by a Qt number, which used to be a mask. Other maps stay as they are."""
    if obj.number("mapIdType") == 1 and len(field.value) == 9 and field.value.startswith(b"\0\0\0\3\0"):
        channel = int.from_bytes(field.value[5:], "big")
        channel = channels.get(str(channel), legacy_channel(channel))
        field.value = b"\0\0\0\5\0" + (1 << channel if channel < 64 else 0).to_bytes(8, "big")


def _legacy_decal(obj):
    """Before 12.2 a decal stores a color and one inverse matrix in place of a projection and a view matrix."""
    projection, view = obj.field("projectionMatrix"), obj.field("viewMatrix")
    if not obj.field("color"):
        obj.set("color", 3, struct.pack("<3f", 1, 1, 1))
    if obj.number("viewType") == 0:
        obj.set("projViewInvMatrix", 14, bytes(64))  # Made in the 2D view, which has no camera.
    if not obj.field("projViewInvMatrix"):
        try:
            if not projection or not view:
                raise ValueError("missing projection/view matrix")
            # Multiplying in this order is inferred, not checked against files saved by both versions.
            projection, view = (np.frombuffer(field.value, "<f4").reshape((4, 4), order="F").astype("f8")
                                for field in (projection, view))
            with np.errstate(over="raise", invalid="raise"):
                inverse = np.linalg.inv(projection @ view).astype("<f4")
            if not np.isfinite(inverse).all():
                raise ValueError("non-finite inverse projection/view matrix")
            inverse = inverse.tobytes(order="F")
        except (ValueError, FloatingPointError, np.linalg.LinAlgError) as problem:
            print(f"Warning: {obj.type}: {problem}; using the legacy empty projection matrix.")
            inverse = bytes(64)
        obj.set("projViewInvMatrix", 14, inverse)
    obj.fields = [field for field in obj.fields if field.name not in ("projectionMatrix", "viewMatrix")]


def _fill_color(obj, step):
    """Before 12.2 every hit of a polygon fill has the color. Since then the fill has it, in its sources."""
    color = next((source.field("color") for source in obj.objects("sources") if source.type == "DataSourceUniform"), None)
    for hit in obj.objects("hits") if color else ():
        hit.set("color", color.code, color.value)


def _all_channels(obj):
    """Older versions write "all channels" with every bit set."""
    channels = obj.field("channelTypes")
    if channels and channels.number & 0xFFFFFFFF == 0x7FFFFF:
        channels.value = b"\xff" * len(channels.value)


def _paint(obj, _step):
    if any(brush.type == "DataBrushFill" for brush in obj.objects("brush")):
        obj.fields = [field for field in obj.fields if field.name != "sourceTransparent"]


def _stencil(obj, _step):
    obj.type = "DataActionPaintProj"
    if matrix := obj.field("stencilMatrix"):
        matrix.name = "projMatrix"
    obj.set("sourceStencil", 18, None)


def _document(obj, step):
    """Painter 10 and older cannot read the color profiles, and crash when one is selected but missing."""
    if not step.registry:
        for name in ("colorManagementACE", "colorManagementOCIO"):
            obj.set(name, 18, None)
        obj.set("colorManagementWorkflow", 9, bytes(4))


def _resolution(obj, step):
    """Painter 10 and older keep the parts of a resolution override in the source itself."""
    field = obj.field("resolutionOverride")
    if step.registry or not field or not field.objects:
        return
    mode, manual = (field.objects[0].field(name) for name in ("mode", "manualValue"))
    at = obj.fields.index(field)
    obj.fields[at:at + 1] = ([Field("manualResolutionOverride", manual.code, manual.value)] if manual else []) + [
        Field("resolutionOverride", 9, mode.value[:4] if mode else bytes(4))]


def _baking(obj, step):
    """Give the target's baker the parameters it knows, under its own names and types."""
    baker, tweaks = obj.field("bakerId"), obj.field("tweaks")
    if not baker:
        return
    baker.value = step.bakers.get(baker.text, baker.text).encode()
    known = step.baking_schema.get(baker.text)
    if not known or not tweaks:
        return
    found = {}
    for tweak in tweaks.objects:
        if name := tweak.field("identifier"):
            name.value = step.tweaks.get(name.text, name.text).encode()
            found[name.text] = tweak
    tweaks.value = [found[name] for name, _ in known if name in found]  # Painter fills in the rest.
    types = dict(map(tuple, known))
    for tweak in tweaks.value:
        type, value = types[tweak.text("identifier")], tweak.field("value")
        if tweak.type != type:
            tweak.type = type
            code = {"DataTweakBool": 10, "DataTweakInt": 5, "DataTweakFloat": 1}.get(type)
            if value and code:
                value.code, value.value = code, bytes([any(value.value)]) if code == 10 else value.value


SPECIAL = {"DataActionDecal": _fill_color, "DataActionPaint": _paint, "DataActionStencil": _stencil, "DataDocument": _document, "BakingTweakList": _baking,
           "DataSourceText": _resolution, "DataSourceVectorial": _resolution}


def prune(root, step, unreadable_graphs=()):
    """Remove what the target cannot read, and the objects that make no sense without it."""
    dropped, disturbed = set(), set()
    for obj, parent in reversed(list(family(root, partial(concerns, step)))):
        if (obj.type in step.blacklist or unreadable_graphs and _graph(obj) in unreadable_graphs
                or (obj in disturbed or concerns(step, obj.shape)) and not _prune(obj, step, dropped)):
            dropped.add(obj)
            disturbed.add(parent)


def _prune(obj, step, dropped):
    """Returns whether the object still makes sense."""
    kept = []
    for field in obj.fields:
        key = f"{obj.type}.{field.name}"
        if field.name in step.blacklist or key in step.blacklist:
            continue
        items = field.value if isinstance(field.value, list) else [field.value]
        left = [item for item in items if item not in dropped]
        if len(left) < len(items):
            if not left and key in NEEDED:
                return False
            if field.code not in ARRAYS:
                continue
            field.value = left
        if key == "BakingTweakList.tweaks":
            _split_tonemapping(field)
        kept.append(field)
    obj.fields = kept
    return True


def _graph(obj):
    """The resource of the Substance graph that a procedural source or filter runs."""
    if obj.type in ("DataSourceProcedural", "DataActionFilterProcedural"):
        for procedural in obj.objects("procedural"):
            return parse_qs(urlsplit(procedural.text("urlToSbsRes") or "").query).get("version", [None])[-1]


def _split_tonemapping(tweaks):
    """Older bakers take the tonemapping bounds as two parameters. Painter crashes when two share a uid."""
    split = []
    for tweak in tweaks.value:
        name = tweak.text("identifier") or ""
        if tweak.type != "DataTweakFloat2" or not name.endswith(".TonemappingBounds"):
            split.append(tweak)
            continue
        for end, part in (("Min", slice(4)), ("Max", slice(4, 8))):
            changed = {"identifier": (STRING, (name.removesuffix("Bounds") + end).encode()),
                       "value": (1, tweak.field("value").value[part])}
            split.append(Object("DataTweakFloat", [Field(field.name, *changed.get(field.name, (field.code, field.value)))
                                                   for field in tweak.fields]))
    tweaks.value, used = split, set()
    highest = max((tweak.number("uid") or 0 for tweak in split), default=0)
    for uid in filter(None, (tweak.field("uid") for tweak in split)):
        if uid.number in used:
            highest += 1
            uid.value = highest.to_bytes(len(uid.value), "little")
        used.add(uid.number)


def project(root, step, lost_fields, unknown_types):
    """Give each object the fields that the target's version of its type has, in its order."""
    for obj in _concerned(root, step):
        known = step.schema.get(obj.type)
        if known is None:
            unknown_types[obj.type] += 1
            continue
        fields = {field.name: field for field in obj.fields}
        lost_fields.update(f"{obj.type}.{name}" for name in fields if name not in known)
        for name, value in step.defaults.get(obj.type, {}).items():
            if name not in fields:
                fields[name] = _default(name, *value)
        obj.fields = [fields[name] for name in known if name in fields]


def _default(name, code, value):
    """A field as a profile spells it: hex for plain values, {type: fields} for objects."""
    def build(item):
        for type, fields in (item or {}).items():
            return Object(type, [_default(name, *field) for name, field in fields.items()])
    return Field(name, code, bytes.fromhex(value) if isinstance(value, str)
                 else list(map(build, value)) if code in ARRAYS else build(value))
