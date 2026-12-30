"""Finds what a conversion would drop from the look of a project, and which pixels would keep it.

Painter's scripts can export a layer, a layer's mask, or one channel of a whole texture set. Each
request names the smallest of these that contains the unsupported feature. The plugin captures them
in the newer Painter, and captures.py puts them into the converted project.
"""
from dataclasses import dataclass, replace
from functools import cache
import hashlib
import json

from .hbo import ARRAYS, Object, Rows

DATASETS = ("paint/document.bin", "paint/default_material.bin")
MASK, LAYER, STACK = "mask_stack", "layer", "full_stack_channel"


@dataclass(frozen=True)
class _Place:
    """Where in the layer tree an object is."""
    path: tuple = ()
    in_mask: bool = False
    layer: int = None
    in_group: bool = False
    label: str = None
    stack: int = None
    layer_stack: int = None
    material: int = None
    material_name: str = None
    stack_index: int = None
    channels: int = None

    def enter(self, obj):
        """The place of an object's own fields."""
        uid, changes = obj.number("uid"), {}
        if obj.type == "DataMaterial":
            changes["material_name"] = obj.text("sceneMaterialName")
        if obj.field("channelTypes"):
            changes["channels"] = obj.number("channelTypes")
        if obj.type in ("DataLayerColor", "DataLayerGroup"):
            changes |= dict(layer=uid, in_group=obj.type == "DataLayerGroup", label=obj.text("label"))
        if obj.type in ("DataStackActions", "DataStackLayers"):
            changes["stack"] = uid
        if obj.type == "DataStackLayers" and self.layer_stack is None:
            changes["layer_stack"] = uid
        return replace(self, **changes)

    def child(self, obj, field, index):
        name = f"{obj.type}.{field.name}"
        changes = dict(path=(*self.path, name, f"[{index}]") if field.code in ARRAYS else (*self.path, name))
        if field.name == "maskActions":
            changes["in_mask"] = True
        elif field.name in ("actions", "subStack"):
            changes["in_mask"] = False
        if name == "DataDocument.materials":
            changes |= dict(material=index, stack_index=None)
        elif name == "DataMaterial.stacks":
            changes["stack_index"] = index
        return replace(self, **changes)


def _place(path, obj):
    place = _Place()
    for parent, field, index in path:
        place = place.enter(parent).child(parent, field, index)
    return place.enter(obj)


def plan(root, profile, dataset, target):
    """The requests for one stream. Their ids do not depend on the target."""
    requests = {}

    def paints(type):
        return type.startswith(("DataAction", "DataSource", "DataLayer")) or type in ("DataStackActions", "DataBlending")

    @cache
    def supported(type):
        return type in profile.renamed_types or type not in profile.blacklist and (type in profile.schema or not paints(type))

    def visit(obj, path):
        if not supported(obj.type):
            if not paints(obj.type):
                return  # A setting: it can only be dropped.
            place = _place(path, obj)
            if obj.type != "DataActionAnchor" or place.in_mask:  # An anchor in a layer has no pixels of its own.
                _add(requests, _request(obj, place, dataset, target))
        for field in obj.fields:
            if (obj.type, field.name) == ("DataMaterialStack", "selections"):
                continue  # Saved selections are not part of the picture.
            if isinstance(field.value, bytes) or isinstance(field.value, Rows) and supported(field.value.shape[0]):
                continue
            for index, child in enumerate(field.value if field.code in ARRAYS else field.objects):
                if isinstance(child, Object):
                    visit(child, (*path, (obj, field, index)))

    visit(root, ())
    return _without_shadowed(list(requests.values()))


def _request(obj, place, dataset, target):
    action = obj.type.startswith(("DataAction", "DataSource"))
    if place.in_mask:
        scope, kind, selector = MASK, "mask", [place.layer, "mask"]
    elif action and not place.in_group or obj.type.startswith("DataLayer"):
        scope, kind, selector = LAYER, "content" if action else "channel", [place.layer, "<channel>"]
    else:
        scope, kind, selector = STACK, "channel", ["<material>", "<stack>", "<channel>"]
    stack = place.stack if place.layer_stack is None else place.layer_stack
    boundary = place.layer if scope != STACK else stack if stack is not None else [place.material, place.stack_index]
    identity = json.dumps(dict(dataset=dataset, scope=scope, kind=kind, boundary=boundary), sort_keys=True, separators=(",", ":"))
    return {
        "id": "rf_" + hashlib.sha256(identity.encode()).hexdigest()[:16],
        "dataset": dataset,
        "target": target,
        "scope": scope,
        "kind": kind,
        "object_type": obj.type,
        "reason": f"unsupported {'mask' if place.in_mask else 'content'} feature {obj.type}",
        "path": list(place.path),
        "layer_uid": place.layer,
        "stack_uid": stack,
        "object_uid": obj.number("uid"),
        "label": obj.text("label") or place.label,
        "material_index": place.material,
        "material_name": place.material_name,
        "stack_index": place.stack_index,
        "capture": {"method": "alg.mapexport.save", "selector": selector}
                   | ({} if scope == MASK else {"channel_mask": place.channels}),
        "preserves_editability": "low" if scope == STACK else "partial",
        "visual_confidence": "unverified",
    }


def _join(old, new, separator):
    return separator.join(filter(None, (old, new))) if new and new not in (old or "").split(separator) else old


def _add(requests, request):
    """Several features can need the same pixels."""
    known = requests.setdefault(request["id"], request)
    if known is request:
        return
    for key, separator in (("reason", "; "), ("object_type", ","), ("label", " + ")):
        known[key] = _join(known[key], request[key], separator)
    _add_channels(known, request)


def _add_channels(known, request):
    old, new = known["capture"].get("channel_mask"), request["capture"].get("channel_mask")
    known["capture"]["channel_mask"] = new if old is None else old if new is None else old | new


def merge(requests):
    """One list out of the plans for several targets."""
    merged = {}
    for request in requests:
        known = merged.setdefault(request["id"], request)
        if known is not request:
            for key in ("reason", "object_type"):
                known[key] = _join(known[key], request[key], ",")
            _add_channels(known, request)
    return list(merged.values())


def _without_shadowed(requests):
    """A captured channel of a whole texture set already contains that channel of its layers."""
    captured = {}
    for request in requests:
        if request["scope"] == STACK:
            place, channels = (request["material_index"], request["stack_index"]), request["capture"]["channel_mask"]
            known = captured.get(place, 0)
            captured[place] = None if known is None or channels is None else known | channels
    kept = []
    for request in requests:
        place, capture = (request["material_index"], request["stack_index"]), request["capture"]
        if request["scope"] == LAYER and place in captured:
            if captured[place] is None or capture["channel_mask"] is None:
                continue
            capture["channel_mask"] &= ~captured[place]
            if not capture["channel_mask"]:
                continue
        kept.append(request)
    return kept
