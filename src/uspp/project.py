"""Open a project, read or edit its features, and save it."""
from array import array
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import tempfile
import cbor2
from . import _model
from ._index import Index
from ._io import plain
from .archive import Archive
from .assets import Asset
from .codecs.image import parse_toc
from .errors import USPPError, fail

DOCUMENT = "paint/document.bin"
_EDITS = "document/edits.cbor"
_MISSING = object()
_NODE = "SELECT id,dataset,kind,offset,occurrence,type,data FROM nodes "
_ITEMS = """SELECT i.data,n.id,n.dataset,n.kind,n.offset,n.occurrence,n.type,n.data
            FROM items i LEFT JOIN nodes n ON n.id=i.child WHERE i.owner=? """


@dataclass(frozen=True)
class RawValue:
    """A stored value whose meaning is unknown; bytes(value) is exactly what the file holds."""
    code: int
    data: bytes

    def __bytes__(self):
        return self.data


@dataclass(frozen=True)
class SampleBlock:
    """Flat stroke positions; pressure and tilt only where every point stores them."""
    positions: array
    dimensions: int
    pressure: array | None
    tilt: array | None


@dataclass(frozen=True)
class ResourceReference:
    node_id: str
    kind: str
    field: str
    identifier: str


class Values(Sequence):
    """A stored array that reads only the items you ask for."""
    def __init__(self, project, record, count):
        self.project, self._identity, self._count = project, record[0], count
        self.id = _public_id(record)

    def __len__(self):
        return self._count

    def _rows(self, condition="", *arguments):
        self.project._check()
        rows = self.project._index.db.execute(_ITEMS + condition + " ORDER BY i.position", (self._identity, *arguments))
        for data, *record in rows:
            yield self.project._wrap(record) if data is None else self.project._value(cbor2.loads(data))

    def __iter__(self):
        return self._rows()

    def __getitem__(self, position):
        if isinstance(position, slice):
            start, stop, step = position.indices(self._count)
            if step == 1:
                return list(self._rows("AND i.position>=? AND i.position<?", start, stop))
            return [self[i] for i in range(start, stop, step)]
        for value in self._rows("AND i.position=?", position + self._count if position < 0 else position):
            return value
        raise IndexError(position)


class Node:
    """One stored object. Unknown types and fields are as accessible as known ones."""
    def __init__(self, project, record):
        self.project, self.id = project, _public_id(record)
        self.dataset, self.native_type = record[1], record[5]
        self._fields = cbor2.loads(record[6])["fields"]

    @property
    def kind(self):
        return _model.KINDS.get(self.native_type, "unknown")

    @property
    def names(self):
        """Every property name, stored or added, in order."""
        added = [k for k in self.project._edits.get(self.id, {}) if isinstance(k, str)]
        return tuple(dict.fromkeys([f["name"] for f in self._fields] + added))

    def _position(self, name):
        if type(name) is int:
            if not 0 <= name < len(self._fields):
                raise IndexError(name)
            return name
        if not isinstance(name, str) or not name:
            raise ValueError("Use a property name or an ordered field index")
        found = [i for i, field in enumerate(self._fields) if field["name"] == name]
        if len(found) > 1:
            fail("PROPERTY_AMBIGUOUS", f"Property {name!r} occurs more than once; use its field index", dataset=self.dataset)
        return found[0] if found else None

    def type_code(self, name):
        """The stored HBO type code of a property, or None."""
        position = self._position(name)
        return self._fields[position]["value"].get("code") if position is not None else None

    def get(self, name, default=_MISSING):
        """Read a property by name, or by field index when a name occurs twice."""
        self.project._check()
        position = self._position(name)
        edits = self.project._edits.get(self.id, {})
        # Edits to stored fields use the field index; older files used its name.
        for key in (name,) if position is None else (position, self._fields[position]["name"]):
            if key in edits:
                return edits[key]
        if position is not None:
            return self.project._value(self._fields[position]["value"])
        if default is _MISSING:
            raise KeyError(name)
        return default

    def set(self, name, value):
        """Change or add a property. Edits live in the .uspp and are not written into .spp files."""
        self.project._check()
        position = self._position(name)
        value = cbor2.loads(cbor2.dumps(value))  # Detach it, and refuse what cannot be saved.
        edits = self.project._edits.setdefault(self.id, {})
        if position is not None:
            edits.pop(self._fields[position]["name"], None)
        edits[name if position is None else position] = value

    def select(self, path):
        """Follow property names and array positions, e.g. ["materials", 0, "stacks"]."""
        value = self
        for step in path:
            value = value.get(step) if hasattr(value, "get") else value[step]
        return value

    @property
    def _name_field(self):
        return "sceneMaterialName" if self.native_type == "DataMaterial" else "label"

    @property
    def name(self):
        return self.get(self._name_field, "")

    @name.setter
    def name(self, value):
        if not isinstance(value, str):
            raise TypeError("Node names must be strings")
        self.set(self._name_field, value)

    @property
    def children(self):
        """Contained objects in stored order."""
        for position in range(len(self._fields)):
            value = self.get(position)
            for item in value if isinstance(value, Values) else (value,):
                if isinstance(item, Node):
                    yield item

    def related(self, role):
        """A known relation such as "layers" or "mask"; ValueError when the type has none."""
        return _model.related(self, role)

    def view(self, stack=None):
        """Known facts as a dict. Pass the material stack to limit channels to those it declares."""
        return _model.view(self, stack)

    stacks = property(lambda self: self.related("stacks") or ())
    layers = property(lambda self: self.related("layers") or ())
    actions = property(lambda self: self.related("actions") or ())
    sources = property(lambda self: self.related("sources") or ())
    channels = property(lambda self: self.related("channels") or ())

    @property
    def asset(self):
        identifier = _model.resource_identifier(self)
        return self.project.asset(identifier) if identifier else None

    def samples(self, size=1024):
        """Yield a stroke's points as numeric blocks, without loading the whole history."""
        if self.native_type not in _model.STROKES:
            raise TypeError("Only strokes have samples")
        dimensions, points = 3 if self.native_type == "DataStroke3D" else 2, self.get("points", ())
        for start in range(0, len(points), size):
            block = points[start:start + size]
            positions = [point.get("position") for point in block]
            if any(len(position) != dimensions for position in positions):
                fail("STROKE_POSITION", "Stroke positions disagree with the stroke type", category="unsupported", dataset=self.dataset)
            pressure, tilt = ([point.get(name, None) for point in block] for name in ("pressure", "tilt"))
            yield SampleBlock(array("f", (n for p in positions for n in p)), dimensions,
                              None if None in pressure else array("f", pressure),
                              None if None in tilt else array("f", (n for t in tilt for n in t)))


class Project:
    """Use uspp.open() in a with block. A project and its nodes are single-threaded.

    Edits are stored beside the untouched source data, so nothing in the original
    file is lost. Painter does not see them: the converter refuses edited projects.
    """
    @classmethod
    def open(cls, path, *, limits=None, cancel=None, converter=None):
        """Open a .uspp, or a .spp when given a Converter."""
        self = cls()
        self._closed, self._resources = False, ExitStack()
        self._edits, self._diagnostics = {}, []
        self._store = self._urls = None
        try:
            if converter is not None:
                packed = self._temporary() / "source.uspp"
                converter.pack(path, packed, cancel=cancel)
                path = packed
            elif Path(path).suffix.lower() == ".spp":
                fail("CONVERTER_REQUIRED", "Opening a .spp needs converter=uspp.Converter(...)", category="missing_resource")
            self.archive = self._resources.enter_context(Archive.open(path, limits=limits, cancel=cancel))
            self.archive._check_supported()
            if self.archive.manifest.get("authored_document") is not None:
                self._edits = self._read_edits()
            return self
        except BaseException:
            self.close()
            raise

    def _temporary(self):
        return Path(self._resources.enter_context(tempfile.TemporaryDirectory(prefix="uspp-")))

    def _read_edits(self):
        if plain(self.archive.manifest["authored_document"]) != dict(version=1, edits=_EDITS):
            fail("EDITS_UNSUPPORTED", "Stored edits use an unsupported format", category="unsupported")
        edits = self._decode_edits(self.archive.read_member(_EDITS, self.archive.limits.max_json_bytes))
        nodes = edits.get("nodes") if isinstance(edits, dict) and edits.get("version") == 1 else None
        if not isinstance(nodes, dict) or any(
                not isinstance(node, str) or not isinstance(changes, dict)
                or any(not (isinstance(k, str) and k or type(k) is int and k >= 0) for k in changes)
                for node, changes in nodes.items()):
            fail("EDITS_INVALID", "Stored edits are malformed", member=_EDITS)
        return nodes

    def _decode_edits(self, raw):
        try:
            return cbor2.loads(raw, max_depth=self.archive.limits.max_depth, allow_duplicate_keys=False)
        except cbor2.CBORDecodeError as error:
            raise USPPError("EDITS_INVALID", "Edits are malformed or nested too deeply", member=_EDITS) from error

    def _check(self):
        if self._closed:
            fail("PROJECT_CLOSED", "Project has been closed", category="lifecycle")
        if self.archive.cancel is not None and self.archive.cancel.is_set():
            fail("CANCELLED", "Operation cancelled", category="cancelled")

    @property
    def _index(self):
        if self._store is None:
            self._store = Index(self._temporary())
            self._resources.callback(self._store.close)
        return self._store

    @property
    def version(self):
        """The Painter version that saved the project, e.g. "12.1", or None."""
        created = self.archive.manifest.get("created_version")
        return f"{created['major']}.{created.get('minor') or 0}" if created and "major" in created else None

    @property
    def edited(self):
        return any(self._edits.values())

    def _objects(self, types=None, datasets=(DOCUMENT,)):
        for dataset in datasets:
            self._check()
            self._index.load(self.archive, dataset)
            query, arguments = _NODE + "WHERE dataset=? AND kind='object'", [dataset]
            if types is not None:
                query += f" AND type IN ({','.join('?' * len(types))})"
                arguments += types
            for record in self._index.db.execute(query + " ORDER BY offset,id", arguments):
                self._check()
                yield Node(self, record)

    @property
    def root(self):
        return self.dataset(DOCUMENT)

    def dataset(self, name):
        """The root node of a dataset, or None when it is not a Painter object stream."""
        self._check()
        identity = self._index.load(self.archive, name)
        return None if identity is None else self._wrap(self._index.db.execute(_NODE + "WHERE id=?", (identity,)).fetchone())

    @property
    def texture_sets(self):
        root = self.root
        return (root,) if root.kind == "texture_set" else root.related("texture_sets") or ()

    @property
    def layers(self):
        """Every layer and group, at any depth, in stored order."""
        return tuple(self._objects(_model.LAYERS))

    @property
    def strokes(self):
        return self._objects(_model.STROKES)

    @property
    def nodes(self):
        """Every object in every dataset. Undecodable datasets are listed in diagnostics."""
        return self._everything()

    def _everything(self, types=None):
        for dataset in self.archive.datasets:
            try:
                yield from self._objects(types, (dataset,))
            except USPPError as error:
                if error.diagnostic.category in ("cancelled", "lifecycle"):
                    raise
                if error.diagnostic not in self._diagnostics:
                    self._diagnostics.append(error.diagnostic)

    @property
    def diagnostics(self):
        return tuple(self._diagnostics)

    def resource_references(self):
        """Yield every known field that names an image, material, shader or similar resource."""
        for node in self._everything([native_type for native_type, _ in _model.RESOURCE_FIELDS]):
            for (native_type, field), kind in _model.RESOURCE_FIELDS.items():
                if native_type == node.native_type and isinstance(value := node.get(field, None), str) and value:
                    yield ResourceReference(node.id, kind, field, value)

    @property
    def assets(self):
        self._check()
        return tuple(Asset(self, info) for info in self.archive.datasets.values())

    def asset(self, identifier):
        """Find an asset by dataset path or by the resource URL a node refers to."""
        self._check()
        datasets = self.archive.datasets
        if identifier not in datasets:
            if self._urls is None:
                toc = self.archive.read_dataset("resources.toc") if "resources.toc" in datasets else b""
                self._urls = {url for kind, url in parse_toc(toc, limits=self.archive.limits, cancel=self.archive.cancel)
                              if kind == "Alg::ResourceImage"}
            path = "resources/" + identifier.rpartition("?version=")[2]
            if identifier not in self._urls or path not in datasets:
                fail("ASSET_NOT_FOUND", "Identifier does not name an asset stored in this project", category="missing_resource")
            identifier = path
        return Asset(self, datasets[identifier])

    def get(self, identity):
        """Find a node or array again by the id it had in this or an earlier session."""
        try:
            dataset, location = identity.rsplit("@", 1)
            offset, kind, occurrence = location.split(":")
            key = dataset, int(offset), kind, int(occurrence)
        except (ValueError, AttributeError) as error:
            raise ValueError("Not a project node id") from error
        self._check()
        self._index.load(self.archive, dataset)
        record = self._index.db.execute(_NODE + "WHERE dataset=? AND offset=? AND kind=? AND occurrence=?", key).fetchone()
        if record is None:
            raise KeyError(identity)
        return self._wrap(record)

    def _wrap(self, record):
        return Node(self, record) if record[2] == "object" else Values(self, record, cbor2.loads(record[6])["count"])

    def _value(self, value):
        if "node_id" in value:
            return self._wrap(self._index.db.execute(_NODE + "WHERE id=?", (value["node_id"],)).fetchone())
        if value["kind"] == "null":
            return None
        if "value" not in value:
            return RawValue(value["code"], value["raw"])
        result = value["value"]
        return int(result) if isinstance(result, str) and value["value_type"].startswith("uint") else result

    def save(self, output):
        """Write a new .uspp with every original member intact plus the edits."""
        self._check()
        if not self.edited:
            return self.archive.write(output)
        edits = cbor2.dumps(dict(version=1, nodes={node: changes for node, changes in self._edits.items() if changes}))
        if len(edits) > self.archive.limits.max_json_bytes:
            fail("EDITS_LIMIT", "Edits exceed the byte limit", category="policy")
        self._decode_edits(edits)  # Never save what open() would refuse.
        manifest = plain(self.archive.manifest) | dict(authored_document=dict(version=1, edits=_EDITS))
        return self.archive.write(output, replace={"manifest.json": json.dumps(manifest).encode(), _EDITS: edits})

    def close(self):
        if not self._closed:
            self._closed = True
            self._resources.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def _public_id(record):
    _, dataset, kind, offset, occurrence, *_ = record
    return f"{dataset}@{offset}:{kind}:{occurrence}"
