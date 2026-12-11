"""Read-only material concepts with references back to authoritative native data.

Classification records observed native concepts, not their evaluated appearance.
Every object keeps its complete ordered native node; opaque datasets stay listed.
"""
from dataclasses import dataclass
from collections.abc import Mapping
from .diagnostics import Diagnostic, fail
from .models import DecodePolicy, DecodedStream, RasterAsset, freeze, plain
from ._source_model import KINDS as _KINDS, CHANNELS as _CHANNELS, channel_type


# Names/relationships come from the engine schemas and raster graph traversal.


def field(node, name):
    """Return a unique field, retaining ambiguity instead of choosing a duplicate."""
    found = [f for f in node.get("fields", ()) if f["name"] == name]
    return found[0]["value"] if len(found) == 1 else None


def integer(node, name, code):
    value = field(node, name)
    if value and value["kind"] == "primitive" and value["code"] == code:
        return int.from_bytes(value["raw"], "little", signed=False)
    return None


def _channel_type(node):
    value = field(node, "type")
    if not value or value["kind"] != "primitive":
        return None
    number = int.from_bytes(value["raw"], "little")
    return channel_type(value['code'],number)


def text(node, name):
    value = field(node, name)
    if value and value["kind"] == "string":
        try:
            return value["raw"].decode("utf-8")
        except UnicodeError:
            pass
    return None


def boolean(node, name):
    value = field(node, name)
    if value and value["kind"] == "primitive" and value["code"] == 10 and value["raw"] in (b"\0", b"\1", b"\xff"):
        return value["raw"] != b"\0"
    return None


def children(node, name):
    value = field(node, name)
    if value and value["kind"] == "array":
        # Retain indexes, including null/unknown entries, for capture association.
        return tuple(enumerate(value["items"]))
    return ()


@dataclass(frozen=True)
class Provenance:
    dataset: str
    member: str
    offset: int
    field_path: tuple

    def to_dict(self):
        return dict(dataset=self.dataset, member=self.member, offset=self.offset,
                    field_path=list(self.field_path))


@dataclass(frozen=True)
class NativeConcept:
    id: str
    kind: str
    type_name: str | bytes
    uid: int | None
    parent_id: str | None
    provenance: Provenance
    native: Mapping

    @property
    def label(self):
        return text(self.native, "label")

    def to_dict(self):
        name = self.type_name if isinstance(self.type_name, str) else None
        return dict(id=self.id, kind=self.kind, type_name=name, uid=self.uid,
                    parent_id=self.parent_id, label=self.label, provenance=self.provenance.to_dict(),
                    native_data="source_stream", interpreted_fields=["uid", "label"])


@dataclass(frozen=True)
class Channel:
    index: int
    # Normalized enum; the original code/value remain in concept.native.
    native_type: int | None
    semantic: str | None
    concept: NativeConcept
    # Neither channel type nor a display name establishes these image semantics.
    color_space: str | None = None
    bit_depth: int | None = None
    normal_convention: str | None = None
    alpha_mode: str | None = None

    def to_dict(self):
        return dict(index=self.index, native_type=self.native_type, semantic=self.semantic,
                    concept_id=self.concept.id, color_space=self.color_space, bit_depth=self.bit_depth,
                    normal_convention=self.normal_convention, alpha_mode=self.alpha_mode)


@dataclass(frozen=True)
class TextureStack:
    dataset: str
    material_index: int
    stack_index: int
    material: NativeConcept
    stack: NativeConcept
    channels: tuple[Channel, ...]

    @property
    def uses_uv_tiles(self):
        return boolean(self.material.native, "useUVTiles")

    def to_dict(self):
        return dict(dataset=self.dataset, material_index=self.material_index, stack_index=self.stack_index,
                    material_id=self.material.id, stack_id=self.stack.id,
                    channels=[c.to_dict() for c in self.channels], uses_uv_tiles=self.uses_uv_tiles,
                    tile_coverage="unknown")


@dataclass(frozen=True)
class SemanticDocument:
    source_version: Mapping
    concepts: tuple[NativeConcept, ...]
    texture_stacks: tuple[TextureStack, ...]
    images: tuple[RasterAsset, ...]
    streams: tuple[DecodedStream, ...]
    diagnostics: tuple[Diagnostic, ...]
    unattempted_datasets: tuple[str, ...]

    @property
    def status(self):
        return "partial" if self.unattempted_datasets or any(
            s.status not in ("decoded", "not_hbo") for s in self.streams) or any(
            d.severity == "error" for d in self.diagnostics) else "inspected"

    def of_kind(self, kind):
        return tuple(c for c in self.concepts if c.kind == kind)

    def to_dict(self):
        return dict(schema_version="1.0", kind="uspp-semantic-inspection", status=self.status,
                    source_version=plain(self.source_version), concepts=[c.to_dict() for c in self.concepts],
                    texture_stacks=[s.to_dict() for s in self.texture_stacks],
                    images=[a.to_dict() for a in self.images],
                    streams=[dict(dataset=s.dataset, member=s.member, status=s.status,
                                  encoding=s.encoding, data_version=s.data_version) for s in self.streams],
                    coverage=dict(concepts="native_name_and_relationship_subset",
                                  native_extensions=sum(c.kind == "native_extension" for c in self.concepts),
                                  unattempted_datasets=list(self.unattempted_datasets),
                                  opaque_datasets=[s.dataset for s in self.streams if s.status != "decoded"],
                                  rendering="not_evaluated", complete_semantics=False),
                    diagnostics=[d.to_dict() for d in self.diagnostics])


def inspect_semantics(archive, *, dataset_paths=None, policy=None, cancel=None):
    archive._ensure_supported()
    archive._ensure_unedited()
    paths = tuple(dataset_paths) if dataset_paths is not None else tuple(d.path for d in archive.iter_datasets())
    streams = tuple(archive.iter_decoded(dataset_paths=paths, policy=policy or DecodePolicy(), cancel=cancel))
    def check_cancel():
        if cancel is not None and cancel.is_set():
            fail("CANCELLED", "Semantic inspection cancelled", category="cancelled")
    check_cancel()
    diagnostics = [d for stream in streams for d in stream.diagnostics]
    attempted = {s.dataset for s in streams}
    unattempted = tuple(p for p in paths if p not in attempted)
    if unattempted:
        diagnostics.append(Diagnostic("SEMANTIC_SCAN_INCOMPLETE", "Some datasets were not inspected within policy", category="policy"))
    version = archive.manifest.get("created_version") or {}
    concepts, stacks = [], []
    by_location = {}
    for stream in streams:
        if stream.status != "decoded":
            continue
        pending = [(stream.tree, (), None, None)]
        uids = set()
        while pending:
            check_cancel()
            node, path, parent, relation = pending.pop()
            if node["kind"] == "object":
                identity = f"{stream.dataset}@{node['offset']}/{'/'.join(str(p) for p in path)}"
                uid = integer(node, "uid", 12)
                kind = _KINDS.get(node["type_name"], "native_extension")
                if relation == "maskActions" and node["type_name"] == "DataStackActions":
                    kind = "mask"
                if relation in ("uvTiles", "enabledUVTileList") and node["type_name"] == "DataInt2Box":
                    kind = "tile_region"
                concept = NativeConcept(identity, kind, node["type_name"], uid, parent,
                                        Provenance(stream.dataset, stream.member, node["offset"], path), node)
                concepts.append(concept)
                by_location[id(node)] = concept
                if uid is not None:
                    if uid in uids:
                        diagnostics.append(Diagnostic("SEMANTIC_UID_AMBIGUOUS", "Object identifier occurs more than once in a source dataset",
                                                      dataset=stream.dataset, offset=node["offset"], category="unsupported"))
                    uids.add(uid)
                names = [f["name"] for f in node["fields"]]
                if len(names) != len(set(names)):
                    diagnostics.append(Diagnostic("SEMANTIC_FIELD_AMBIGUOUS", "Duplicate fields are retained but not interpreted as unique values",
                                                  dataset=stream.dataset, offset=node["offset"], category="unsupported"))
                for index in reversed(range(len(node["fields"]))):
                    pending.append((node["fields"][index]["value"], path + ("fields", index), identity, node["fields"][index]["name"]))
            elif node["kind"] == "array":
                for index in reversed(range(len(node["items"]))):
                    pending.append((node["items"][index], path + ("items", index), parent, relation))
        root = stream.tree
        if root["kind"] != "object":
            continue
        if root["type_name"] == "DataDocument":
            materials = children(root, "materials")
        elif root["type_name"] == "DataMaterial":
            materials = ((0, root),)
        else:
            materials = ()
        for mi, material in materials:
            check_cancel()
            if material["kind"] != "object" or material["type_name"] != "DataMaterial":
                continue
            for si, stack in children(material, "stacks"):
                if stack["kind"] != "object" or stack["type_name"] != "DataMaterialStack":
                    continue
                channels = []
                for ci, channel in children(stack, "channels"):
                    if channel["kind"] != "object" or channel["type_name"] != "DataChannel":
                        continue
                    native_type = _channel_type(channel)
                    channels.append(Channel(ci, native_type, _CHANNELS.get(native_type), by_location[id(channel)]))
                stacks.append(TextureStack(stream.dataset, mi, si, by_location[id(material)],
                                           by_location[id(stack)], tuple(channels)))
    return SemanticDocument(freeze(version if isinstance(version, Mapping) else {}), tuple(concepts), tuple(stacks),
                            tuple(archive.iter_rasters()) if "raster_extraction" in archive.capabilities else (),
                            streams, tuple(diagnostics), unattempted)
