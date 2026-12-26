"""Puts captured pixels into a project in place of features that the target cannot draw."""
from collections import Counter, defaultdict
from copy import deepcopy
import itertools
import json
import struct

from .capture_plan import LAYER, MASK, STACK
from .channels import LEGACY_USER, MASK as MASK_CODE, USERS, WIDE_MASK, legacy_channel, widen_mask
from .hbo import ARRAYS, Field, Object, walk

# Painter's scripts and its files number the channels differently, so names decide first. These
# numbers were checked against a project saved by Painter 8.3.
CHANNELS = {"basecolor": 0, "basecolour": 0, "base": 0, "diffuse": 0, "height": 1, "roughness": 7, "metallic": 13,
            "metalness": 13, "normal": 22, "normalopengl": 22, "normaldirectx": 22}
CHANNELS |= {f"user{index}": LEGACY_USER + index for index in range(USERS)}
LABELS = {0: "Base Color", 1: "Height", 7: "Roughness", 13: "Metallic", 22: "Normal"}
LABELS |= {LEGACY_USER + index: f"User{index}" for index in range(USERS)}
CODES = {name: code for code, names in {
    1: "backfaceCullingAngle backfaceCullingHardness cylinderCullingAngle depth depthCullingHardness opacity rotation sideHardness",
    2: "GUIPivot positionUV scaleFactors scalePhysicalSize translation",
    3: "dddEulerAngles dddPosition dddSize position3D tangentColumnNext tangentColumnPrev tangentRowNext tangentRowPrev",
    6: "gridSize value",
    9: "alphaType colorTag dddWrap filtering geometryMaskType main maskInitial projection scaleMode uvFlip uvSamplingWrap workflowLegacy",
    10: "GUIScaleRatioLocked GUIcollapsedState backfaceCulling cylinderHideCaps depthCulling enabled enabledGeometryMask "
        "enabledMeshDefault enabledUVTileDefault explicitPersistentCachePin gammaCompensation maskEnabled "
        "physicalSizeBoundedByScaleFactors stickyState",
    11: "changeFlags count tags uvTransferChannel", 12: "uid", 14: "matrix", 15: "selection",
    16: "label urlToBitmapRes workflowACE workflowOCIO",
    17: "enabledMeshList enabledUVTileList perChannelBlending stickyBackupVertices vertices",
    18: "actions bitmap dddGrid maskActions subStack uvGrid", 19: "items sources",
    20: "colorSpaceOverride symmetry uvTransformation"}.items() for name in names.split()}
FORMATS = {1: "<f", 2: "<2f", 3: "<3f", 6: "<2i", 9: "<i", 10: "<B", 11: "<I", 12: "<q", 14: "<16f", 15: "<q"}


def _new(type, channels=None, /, **values):
    """An object with these fields. Channels, if any, are its channelTypes as a stored (code, mask)."""
    fields = [Field("channelTypes", *channels)] if channels else []
    for name, value in values.items():
        code = CODES[name]
        if code in FORMATS:
            value = struct.pack(FORMATS[code], *value if isinstance(value, (tuple, list)) else (value,))
        fields.append(Field(name, code, value.encode() if isinstance(value, str) else value))
    return Object(type, fields)


def _flat_grid(uid):
    """The warp grid of a fill that is not warped."""
    def tangent(at, axis, step):
        return tuple(step / 3 if index == axis and 0 <= at[axis] + step <= 2 else 0 for index in range(3))

    return _new("DataGridDeformation", uid=uid, depth=0.1, gridSize=(3, 3), stickyBackupVertices=[], stickyState=False, vertices=[
        _new("DataGridVertex", position3D=(x - 1, y - 1, 0), positionUV=(x / 2, y / 2),
             tangentColumnNext=tangent((x, y), 0, 1), tangentColumnPrev=tangent((x, y), 0, -1),
             tangentRowNext=tangent((x, y), 1, 1), tangentRowPrev=tangent((x, y), 1, -1)) for y in range(3) for x in range(3)])


def _set(obj, **values):
    for field in _new("", **values).fields:
        obj.set(field.name, field.code, field.value)


def texture_sets(root):
    """The (material index, stack index) and object of every stack of layers."""
    materials = [root] if root.type == "DataMaterial" else root.objects("materials")
    return {(material_index, stack_index): stack for material_index, material in enumerate(materials)
            for stack_index, stack in enumerate(material.objects("stacks"))}


def _place(asset):
    return asset.get("material_index"), asset.get("stack_index")


def _tiles(assets):
    """The assets of each UV tile, those without a tile first."""
    tiles = defaultdict(list)
    for asset in assets:
        tiles[asset.get("uv_tile")].append(asset)
    return sorted(tiles.items(), key=lambda item: item[0] or 0)


class Captures:
    """The requests that apply to a build, and for each request id its prepared assets."""

    def __init__(self, requests, assets):
        self.requests, self.assets, self.done = requests, assets, Counter()

    def apply(self, root, dataset):
        """Change the objects of one stream."""
        wanted = {MASK: {}, LAYER: {}, STACK: defaultdict(list)}
        for request in self.requests:
            assets, scope = self.assets.get(request["id"]), request["scope"]
            if not assets or request.get("dataset") not in (None, dataset):
                continue
            if scope == STACK:
                wanted[scope][request.get("stack_uid"), _place(request)] += assets
            elif scope in wanted:
                wanted[scope][request["layer_uid"]] = assets
            else:  # Versions before the full stack scope captured effects that already contain their mask.
                raise ValueError(f"The {scope} captures already contain the mask; capture this project again")
        if not any(wanted.values()):
            return
        self.wide = any(field.code == WIDE_MASK for obj in walk(root) for field in obj.fields if field.name == "channelTypes")
        self.uids = itertools.count(max(obj.number("uid") or 0 for obj in walk(root)) + 1001)
        sets = texture_sets(root)
        self.stored_channels = {(*place, index): self._stored_channel(channel) for place, stack in sets.items()
                                for index, channel in enumerate(stack.objects("channels"))}
        covered = defaultdict(int)
        for asset in itertools.chain(*wanted[STACK].values()):
            if (channel := self._channel(asset)) is not None:
                covered[_place(asset)] |= 1 << channel

        def visible(assets):
            """The assets that the capture of a whole texture set does not already show."""
            return [asset for asset in assets or () if asset.get("kind") == "mask" or not (
                (channel := self._channel(asset)) is not None and covered[_place(asset)] >> channel & 1)]

        for obj in list(walk(root)):
            if obj.type in ("DataLayerColor", "DataLayerGroup"):
                uid = obj.number("uid")
                self._replace_layer(obj, visible(wanted[LAYER].get(uid)), visible(wanted[MASK].get(uid)))
        for place, stack in sets.items():
            for layers in stack.objects("stack"):
                assets = [asset for (uid, where), assets in wanted[STACK].items() for asset in assets
                          if _place(asset) == place and (where == place or None in where and uid == layers.number("uid"))]
                if assets and (group := self._group(assets)):
                    layers.field("items").value.append(group)  # The last layer is the topmost.
                    self.done["texture sets"] += 1

    def _replace_layer(self, layer, content, mask_assets):
        masks = [asset for asset in mask_assets if asset.get("kind") == "mask"]
        tiled = content or [asset for asset in mask_assets if asset.get("kind") != "mask"]
        if any(asset.get("uv_tile") is not None for asset in tiled + masks):
            # A layer has one mask for all UV tiles, so each tile becomes a layer of its own in a group.
            mask_of = {tile: assets[0]["url"] for tile, assets in _tiles(masks)}
            layers = [self._layer("Universal SPP raster tile", tile, assets, mask_of.get(tile)) for tile, assets in _tiles(tiled)]
            if layers := [made for made in layers if made]:
                if layer.type != "DataLayerGroup":
                    layer.type = "DataLayerGroup"
                    _set(layer, GUIcollapsedState=True)
                _set(layer, actions=self._stack([]), subStack=self._stack(layers, "DataStackLayers"))
                if masks:
                    _set(layer, maskActions=None, maskEnabled=False, maskInitial=1)
                    self.done["masks"] += 1
                self.done["layers"] += 1
                return
        if mask_assets:
            _set(layer, maskActions=self._mask((masks or mask_assets)[0]["url"]))
            self.done["masks"] += 1
        if content and layer.type == "DataLayerColor":
            if fill := self._fill("Universal SPP raster layer", content):
                _set(layer, actions=self._stack([fill]))
                self.done["layers"] += 1
        elif content and (made := self._layer("Universal SPP raster group", None, content)):
            _set(layer, subStack=self._stack([made], "DataStackLayers"))
            self.done["layers"] += 1

    def _stored_channel(self, channel):
        """The number of a DataChannel. Painter 12.1 stores it as such, older versions as a mask."""
        field = channel.field("type")
        if field and field.code == 9:
            return legacy_channel(field.number)
        if field and field.code == 21 and field.number.bit_count() == 1:
            return field.number.bit_length() - 1

    def _channel(self, asset):
        name = "".join(filter(str.isalnum, str(asset.get("channel") or "").lower()))
        channel = CHANNELS.get(name, asset.get("channel_type"))
        if channel is None or channel < 0:
            return self.stored_channels.get((*_place(asset), asset.get("channel_index")))
        channel = legacy_channel(channel)
        return channel if channel < 63 else None

    def _channels(self, mask):
        return (WIDE_MASK, widen_mask(mask)) if self.wide else (MASK_CODE, struct.pack("<Q", mask))

    def _stack(self, items, type="DataStackActions"):
        return _new(type, items=items, uid=next(self.uids))

    def _source(self, url, channel):
        automatic = _new("DataColorSpaceOverride", main=0, workflowACE="", workflowLegacy=0, workflowOCIO="")
        bitmap = _new("DataBitmap", uid=next(self.uids), alphaType=0, colorSpaceOverride=automatic, urlToBitmapRes=url)
        return _new("DataSourceBitmap", self._channels(1 << channel), uid=next(self.uids), opacity=1, bitmap=bitmap)

    def _fill(self, label, assets):
        images = dict.fromkeys((asset["url"], self._channel(asset)) for asset in assets)
        images = [(url, channel) for url, channel in images if channel is not None]
        mask = sum(1 << channel for channel in {channel for _, channel in images})
        return images and self._fill_with([self._source(*image) for image in images], mask, label)

    def _fill_with(self, sources, mask, label):
        """A plain UV fill with every field of Painter 12.2, as Painter refuses a project that lacks one of its own."""
        placing = _new("Data2DTransformation", GUIPivot=(.5, .5), GUIScaleRatioLocked=True, physicalSizeBoundedByScaleFactors=False,
                       rotation=0, scaleFactors=(1, 1), scaleMode=0, scalePhysicalSize=(10, 10), translation=(0, 0))
        symmetry = _new("DataSymmetry", count=0, enabled=False, uvFlip=0, matrix=[float(at % 5 == 0) for at in range(16)])
        return _new("DataActionFill", self._channels(mask), uid=next(self.uids), enabled=True, filtering=2, projection=0,
                    label=label, sources=sources, uvTransformation=placing, symmetry=symmetry, dddGrid=_flat_grid(next(self.uids)),
                    uvGrid=None, uvSamplingWrap=3, uvTransferChannel=0, dddEulerAngles=(0, 0, 0), dddPosition=(0, 0, 0),
                    dddSize=(1, 1, 1), dddWrap=1, backfaceCulling=False, backfaceCullingAngle=.5, backfaceCullingHardness=.5,
                    cylinderCullingAngle=1, cylinderHideCaps=False, depthCulling=True, depthCullingHardness=.75, sideHardness=.5,
                    perChannelBlending=[], selection=0, tags=0, changeFlags=1)

    def _mask(self, url):
        return self._stack([self._fill_with([self._source(url, 0)], 0, "Universal SPP raster mask")])

    def _layer_fields(self, label, tile=None):
        """What a layer and a group have in common."""
        boxes = [] if tile is None else [_new("DataInt2Box", value=((tile - 1001) % 10, (tile - 1001) // 10))]
        return dict(colorTag=0, enabled=True, enabledGeometryMask=True, enabledMeshDefault=True, enabledMeshList=[],
                    enabledUVTileDefault=tile is None, enabledUVTileList=boxes, gammaCompensation=False, geometryMaskType=0,
                    label=label, maskEnabled=True, maskInitial=1, perChannelBlending=[], uid=next(self.uids),
                    explicitPersistentCachePin=False)

    def _layer(self, label, tile, assets, mask=None):
        label = label if tile is None else f"{label} {tile}"
        if fill := self._fill(label, assets):
            return _new("DataLayerColor", actions=self._stack([fill]), maskActions=self._mask(mask) if mask else None,
                        **self._layer_fields(label, tile))

    def _group(self, assets):
        layers = [made for made in (self._layer("Raster", tile, found) for tile, found in _tiles(assets)) if made]
        if layers:
            channels = dict.fromkeys(LABELS.get(self._channel(asset)) for asset in assets)
            names = ", ".join(filter(None, channels)) or "Channels"
            return _new("DataLayerGroup", GUIcollapsedState=False, actions=self._stack([]), maskActions=None,
                        subStack=self._stack(layers, "DataStackLayers"),
                        **self._layer_fields(f"Universal SPP Raster - {names}"))
