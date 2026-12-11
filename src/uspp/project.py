"""Consumer project model: one source reader, lazy values and portable authoring."""
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from array import array
from dataclasses import dataclass
from pathlib import Path
import json
import tempfile
import cbor2

from .archive import Archive
from .diagnostics import USPPError, fail
from .models import DecodePolicy, plain, _binary_view
from ._project_index import ProjectIndex
from ._source_model import KINDS as _KINDS


_EDITS_MEMBER = "document/edits.cbor"
_MISSING = object()
_COLLECTION_TYPES = {"layers": ("DataLayerColor", "DataLayerGroup"),
                     "strokes": ("DataStroke", "DataStroke3D")}


@dataclass(frozen=True)
class SampleBlock:
    """Flat numeric position samples; source matrices remain on the stroke node."""
    positions: array
    dimensions: int
    coordinate_space: str
    pressure: array | None
    tilt: array | None


_ITEMS_QUERY = """SELECT i.child,i.data,n.dataset,n.kind,n.offset,n.occurrence,n.type,n.data
                  FROM items i LEFT JOIN nodes n ON n.id=i.child WHERE i.owner=?"""


class NativeValue:
    """An uninterpreted value, with exact bytes rather than a guessed meaning."""
    def __init__(self, project, dataset, data):
        self.project, self.dataset, self.native = project, dataset, data

    def __bytes__(self):
        self.project._check()
        return self.native["raw"]


class Values(Sequence):
    """A native array; reads selected rows instead of loading the entire history."""
    def __init__(self, project, identity, dataset, count):
        self.project, self.identity, self.dataset, self.count = project, identity, dataset, count

    def __len__(self):
        self.project._check()
        return self.count

    @property
    def id(self):
        self.project._check()
        return self.project._index.public_id(self.identity)

    def __getitem__(self, position):
        self.project._check()
        if isinstance(position, slice):
            start, stop, step = position.indices(self.count)
            if step == 1:
                rows = self.project._index.db.execute(_ITEMS_QUERY + " AND i.position>=? AND i.position<? ORDER BY i.position",
                                                      (self.identity, start, stop))
                return [self.project._array_value(self.dataset, row) for row in rows]
            return [self[i] for i in range(start, stop, step)]
        if position < 0:
            position += self.count
        row = self.project._index.db.execute(_ITEMS_QUERY + " AND i.position=?",
                                            (self.identity, position)).fetchone()
        if row is None:
            raise IndexError(position)
        return self.project._array_value(self.dataset, row)

    def __iter__(self):
        self.project._check()
        rows = self.project._index.db.execute(_ITEMS_QUERY + " ORDER BY i.position", (self.identity,))
        while block := rows.fetchmany(256):
            self.project._check()
            for row in block:
                yield self.project._array_value(self.dataset, row)


class Properties(Mapping):
    def __init__(self, node):
        self.node = node

    def __iter__(self):
        # Duplicate names remain in node.native; name lookup reports ambiguity.
        return iter(dict.fromkeys([f["name"] for f in self.node._native["fields"] if isinstance(f["name"], str)] +
                                  [k for k in self.node.project._edits.get(self.node.id, {}) if isinstance(k, str)]))

    def __len__(self):
        return sum(1 for _ in self)

    def __getitem__(self, name):
        return self.node.get(name)


class Node:
    def __init__(self, project, identity, *, record=None):
        self.project, self._identity = project, identity
        project._check()
        dataset, kind, offset, occurrence, native_type, data = record or project._index.record(identity)
        self.dataset, self.native_type = dataset, native_type
        self._native = cbor2.loads(data)
        self.id = f"{dataset}@{offset}:{kind}:{occurrence}"

    @property
    def kind(self):
        return _KINDS.get(self.native_type, "native_extension")

    def related(self, role):
        """Source-ordered domain relation; raw fields remain available through get()."""
        from ._source_model import related
        self.project._check()
        return related(self,role)

    def view(self, *, stack=None):
        """Shared source facts and references; not evaluated target appearance."""
        from ._source_model import view
        self.project._check()
        return view(self,stack)

    @property
    def stacks(self): return self.related('stacks') or ()
    @property
    def layers(self): return self.related('layers') or ()
    @property
    def actions(self): return self.related('actions') or ()
    @property
    def sources(self): return self.related('sources') or ()
    @property
    def channels(self): return self.related('channels') or ()
    @property
    def asset(self):
        from ._source_model import resource_identifier
        identifier = resource_identifier(self)
        return self.project.asset(identifier) if identifier else None

    @property
    def native(self):
        self.project._check()
        # Return a detached view: native description is not the authoring API.
        result = _binary_view(self._native, dataset=self.dataset,
            member=self.project.archive._dataset_map[self.dataset].data_file, digest=None,
            embed_binary=False, max_embed_bytes=0)[0]
        for field in result["fields"]:
            if "node_id" in field["value"]:
                field["value"] = {"$ref": self.project._index.public_id(field["value"]["node_id"])}
        return result

    @property
    def properties(self):
        return Properties(self)

    def _field_index(self, name):
        if type(name) is int:
            if not 0 <= name < len(self._native["fields"]):
                raise IndexError(name)
            return name
        if not isinstance(name, str) or not name:
            raise ValueError("Use a nonempty property name or an ordered field index")
        matches = [i for i, field in enumerate(self._native["fields"]) if field["name"] == name]
        if len(matches) > 1:
            fail("PROJECT_PROPERTY_AMBIGUOUS", f"Property {name!r} occurs more than once; use an ordered field index", dataset=self.dataset)
        return matches[0] if matches else None

    def get(self, name, default=_MISSING):
        self.project._check()
        index = self._field_index(name)
        edits = self.project._edits.get(self.id, {})
        if index is not None and index in edits:
            return edits[index]
        if name in edits:
            return edits[name]
        if index is not None:
            field = self._native["fields"][index]
            if isinstance(field["name"], str) and field["name"] in edits:
                return edits[field["name"]]
            return self.project._value(self.dataset, field["value"])
        if default is not _MISSING:
            return default
        raise KeyError(name)

    def set(self, name, value):
        self.project._check()
        index = self._field_index(name)
        value = cbor2.loads(cbor2.dumps(value))
        edits = self.project._edits.setdefault(self.id, {})
        if index is not None:
            field_name = self._native["fields"][index]["name"]
            if isinstance(field_name, str):
                edits.pop(field_name, None)
        edits[index if index is not None else name] = value

    @property
    def name(self):
        return self.get("sceneMaterialName" if self.native_type == "DataMaterial" else "label", "")

    @name.setter
    def name(self, value):
        if not isinstance(value, str):
            raise TypeError("Node names must be strings")
        self.set("sceneMaterialName" if self.native_type == "DataMaterial" else "label", value)

    @property
    def children(self):
        """Contained objects in source order; dependencies are ordinary properties."""
        for index, field in enumerate(self._native["fields"]):
            edits = self.project._edits.get(self.id, {})
            name = field["name"]
            if index in edits:
                value = edits[index]
            elif isinstance(name, str) and name in edits:
                value = edits[name]
            else:
                value = self.project._value(self.dataset, field["value"])
            if isinstance(value, Node):
                yield value
            elif isinstance(value, Values):
                for item in value:
                    if isinstance(item, Node):
                        yield item

    @property
    def samples(self):
        """Iterate numeric blocks without constructing a point list for the stroke.

        Only pressure/tilt stored on each point are paired with that point. Other
        source curves remain accessible as properties; no pairing is invented.
        """
        if self.kind != "stroke":
            raise TypeError("Only stroke nodes have sample blocks")
        points = self.get("points", ())
        for start in range(0, len(points), 1024):
            yield self.read_samples(start)

    def read_samples(self, start=0, count=1024):
        """Read a selected point block; bindings can page without replaying history."""
        if self.kind != "stroke":
            raise TypeError("Only stroke nodes have sample blocks")
        if type(start) is not int or start < 0 or type(count) is not int or count < 1:
            raise ValueError("Sample start must be nonnegative and count positive")
        dimensions = 3 if self.native_type == "DataStroke3D" else 2
        positions, pressures, tilts = array('f'), [], []
        for point in self.get("points", ())[start:start+count]:
            position = point.get("position")
            if len(position) != dimensions:
                fail("STROKE_POSITION_UNSUPPORTED", "Stroke position dimensions disagree with native stroke type", category="unsupported")
            positions.extend(map(float, position))
            pressures.append(point.get("pressure", None))
            tilts.append(point.get("tilt", None))
        return _sample_block(positions, dimensions, pressures, tilts)


class Project:
    """Open a project and use named features without decoding source records.

    Handles and their node/array views are single-threaded and owned by a with
    block. Authored properties are portable SDK edits, not native SPP rewrites.
    Pass an existing LegacyBackend to read SPP through its isolated source reader;
    the project owns and removes the packed intermediate when closed.
    """
    @classmethod
    def open(cls, path, *, policy=None, decode_policy=None, cancel=None, backend=None):
        self = cls()
        self._closed = False
        self._resources = ExitStack()
        self._cancel = cancel
        self.decode_policy = decode_policy or DecodePolicy(max_bytes=1024**3,
            max_nodes=100_000_000, max_items=10_000_000, max_milliseconds=3_600_000)
        if not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("decode_policy must be a DecodePolicy")
        self._edits = {}
        self._diagnostics = []
        self._asset_resources = None
        try:
            if backend is not None:
                directory = self._resources.enter_context(tempfile.TemporaryDirectory(prefix="uspp-source-"))
                packed = Path(directory) / "source.uspp"
                backend.pack(path, packed, cancel=cancel)
                path = packed
                if policy is None:
                    policy = backend.archive_policy
            self.archive = self._resources.enter_context(Archive.open(path, policy=policy))
            directory = self._resources.enter_context(tempfile.TemporaryDirectory(prefix="uspp-project-"))
            self._index = ProjectIndex(directory)
            self._resources.callback(self._index.close)
            self.archive._ensure_supported()
            descriptor = self.archive.manifest.get("authored_document")
            if descriptor is not None:
                if not isinstance(descriptor, Mapping) or dict(descriptor) != dict(version=1, edits=_EDITS_MEMBER):
                    fail("PROJECT_FORMAT_UNSUPPORTED", "Authored document descriptor is unsupported", category="unsupported")
                from ._documents import validate_document
                member = self.archive._members.get(_EDITS_MEMBER)
                if member is None:
                    fail("PROJECT_EDITS_MISSING", "Authored property data is missing", category="missing_resource")
                if member.file_size > self.archive.policy.max_json_bytes:
                    fail("PROJECT_EDITS_LIMIT", "Authored properties exceed metadata byte policy", category="policy")
                try:
                    with self.archive.open_member(_EDITS_MEMBER) as source:
                        edits = cbor2.load(source, max_depth=self.archive.policy.max_json_depth,
                                          allow_duplicate_keys=False)
                except cbor2.CBORDecodeError as error:
                    raise USPPError("PROJECT_EDITS_INVALID", "Authored property data is not valid CBOR") from error
                validate_document(edits, "authored-edits.schema.json")
                self._edits = edits["nodes"]
            return self
        except BaseException:
            self.close()
            raise

    def _check(self):
        if self._closed:
            fail("PROJECT_CLOSED", "Project has been closed", category="lifecycle")
        if self._cancel is not None and self._cancel.is_set():
            fail("CANCELLED", "Project operation cancelled", category="cancelled")

    def _load(self, dataset):
        self._check()
        return self._index.load(self.archive, dataset, self.decode_policy, self._cancel)

    def dataset(self, name):
        result = self._load(name)
        if result["root"] is None:
            return None
        return Node(self, result["root"])

    @property
    def root(self):
        return self.dataset("paint/document.bin")

    @property
    def texture_sets(self):
        root = self.root
        if root is None:
            return ()
        return (root,) if root.kind == 'texture_set' else root.related('texture_sets') or ()

    @property
    def layers(self):
        return tuple(self._of_types(_COLLECTION_TYPES["layers"]))

    @property
    def strokes(self):
        return self._of_types(_COLLECTION_TYPES["strokes"])

    def _of_types(self, types):
        self._load("paint/document.bin")
        placeholders = ",".join("?" for _ in types)
        rows = self._index.db.execute(f"SELECT id FROM nodes WHERE dataset=? AND type IN ({placeholders}) ORDER BY offset,id",
            ("paint/document.bin", *types))
        for row in rows:
            yield Node(self, row[0])

    def read_nodes(self, *, collection="nodes", after=None, count=256):
        """Read a retryable page; the last node ID selects the following page."""
        self._check()
        if collection not in ("nodes", "layers", "strokes") or type(count) is not int or not 1 <= count <= 1024:
            raise ValueError("Choose nodes/layers/strokes and a page size from 1 through 1024")
        paths = [d.path for d in self.archive.iter_datasets()] if collection == "nodes" else ["paint/document.bin"]
        offset, occurrence = -1, -1
        if after is not None:
            previous = self.get(after)
            if not isinstance(previous, Node) or previous.dataset not in paths:
                raise ValueError("Page position must be a node in the selected collection's datasets")
            paths = paths[paths.index(previous.dataset):]
            _, _, offset, occurrence, _, _ = self._index.record(previous._identity)
        result = []
        for path in paths:
            try:
                self._load(path)
            except USPPError as error:
                if error.diagnostic.category == "cancelled":
                    raise
                if error.diagnostic not in self._diagnostics:
                    self._diagnostics.append(error.diagnostic)
                continue
            query = "SELECT id,dataset,kind,offset,occurrence,type,data FROM nodes WHERE dataset=? AND kind='object' AND (offset,occurrence)>(?,?)"
            arguments = [path, offset, occurrence]
            if collection in _COLLECTION_TYPES:
                types = _COLLECTION_TYPES[collection]
                query += " AND type IN (" + ",".join("?" for _ in types) + ")"
                arguments.extend(types)
            query += " ORDER BY offset,occurrence LIMIT ?"
            arguments.append(count-len(result))
            for row in self._index.db.execute(query, arguments):
                result.append(Node(self, row[0], record=row[1:]))
            if len(result) == count:
                break
            offset, occurrence = -1, -1
        return result

    @property
    def nodes(self):
        for dataset in self.archive.iter_datasets():
            try:
                self._load(dataset.path)
            except USPPError as error:
                if error.diagnostic.category == "cancelled":
                    raise
                if error.diagnostic not in self._diagnostics:
                    self._diagnostics.append(error.diagnostic)
                continue
            rows = self._index.db.execute("SELECT id FROM nodes WHERE dataset=? AND kind='object' ORDER BY offset,id", (dataset.path,))
            for row in rows:
                self._check()
                yield Node(self, row[0])

    @property
    def diagnostics(self):
        return tuple(self._diagnostics)

    def open_dataset(self, name):
        """Open exact original bytes, including datasets with unknown encodings."""
        self._check()
        return self.archive.open_dataset(name)

    @property
    def assets(self):
        """All logical datasets, including opaque resources, without decoding the graph."""
        from .assets import Asset
        self._check()
        return tuple(Asset(self, dataset) for dataset in self.archive.iter_datasets())

    def asset(self, identifier):
        """Select a logical dataset or an exact resource-table identifier; no host I/O."""
        from .assets import Asset
        self._check()
        dataset = self.archive._dataset_map.get(identifier)
        if dataset is None:
            if self._asset_resources is None:
                from .embedded_resources import inspect_embedded_resources
                self._asset_resources = inspect_embedded_resources(self.archive, policy=self.decode_policy, cancel=self._cancel)
            matches = [entry for entry in self._asset_resources.entries if entry.identifier_text == identifier]
            if len(matches) != 1 or matches[0].status != 'matched':
                fail('ASSET_UNRESOLVED', 'Asset identifier has no unique supported source association', category='missing_resource')
            dataset = self.archive._dataset_map[matches[0].payload['dataset']]
        return Asset(self, dataset)

    def get(self, identity):
        try:
            dataset, location = identity.rsplit("@", 1)
            offset, kind, occurrence = location.split(":")
            offset, occurrence = int(offset), int(occurrence)
        except (ValueError, AttributeError) as exc:
            raise ValueError("Not a project node ID") from exc
        self._load(dataset)
        row = self._index.db.execute("SELECT id FROM nodes WHERE dataset=? AND offset=? AND kind=? AND occurrence=?",
                                    (dataset, offset, kind, occurrence)).fetchone()
        if row is None:
            raise KeyError(identity)
        return self._node_value(row[0], self._index.record(row[0]))

    def _value(self, dataset, value):
        if "node_id" in value:
            identity = value["node_id"]
            return self._node_value(identity, self._index.record(identity))
        if value["kind"] == "null":
            return None
        if "value" not in value:
            return NativeValue(self, dataset, value)
        result = value["value"]
        if value.get("value_type", "").startswith("uint") and isinstance(result, str):
            return int(result)
        return result

    def _array_value(self, dataset, row):
        child, data = row[:2]
        return self._node_value(child, row[2:]) if child is not None else self._value(dataset, cbor2.loads(data))

    def _node_value(self, identity, record):
        dataset, kind, _, _, _, data = record
        return Node(self, identity, record=record) if kind == "object" else Values(self, identity, dataset, cbor2.loads(data)["count"])

    def save(self, output):
        """Preserve all source members and save authored SDK property changes."""
        from .writer import ArchiveWriter
        self._check()
        if not self._edits:
            return ArchiveWriter().rewrite(self.archive, output, cancel=self._cancel)
        manifest = plain(self.archive.manifest)
        manifest["authored_document"] = dict(version=1, edits=_EDITS_MEMBER)
        edits = dict(version=1, nodes=self._edits)
        encoded = cbor2.dumps(edits)
        if len(encoded) > self.archive.policy.max_json_bytes:
            fail("PROJECT_EDITS_LIMIT", "Authored properties exceed metadata byte policy", category="policy")
        # Apply the reader's nesting limit before publishing authored metadata.
        try:
            cbor2.loads(encoded, max_depth=self.archive.policy.max_json_depth)
        except cbor2.CBORDecodeError as error:
            raise USPPError("PROJECT_EDITS_LIMIT", "Authored properties exceed metadata nesting policy", category="policy") from error
        return ArchiveWriter().update_members(self.archive, output, {
            "manifest.json": json.dumps(manifest, ensure_ascii=True, allow_nan=False).encode("ascii"),
            _EDITS_MEMBER: encoded,
        }, cancel=self._cancel)

    def close(self):
        if not self._closed:
            self._closed = True
            self._resources.close()

    def __enter__(self):
        try:
            self._check()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *error):
        self.close()


def _sample_block(positions, dimensions, pressures, tilts):
    pressure = array('f', map(float, pressures)) if pressures and all(p is not None for p in pressures) else None
    tilt = array('f', (float(number) for value in tilts for number in value)) if tilts and all(t is not None for t in tilts) else None
    return SampleBlock(positions, dimensions, f"source_{dimensions}d", pressure, tilt)
