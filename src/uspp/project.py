"""A Painter project: nodes you can read and edit, and the assets stored with them."""
from contextlib import ExitStack
import json
from pathlib import Path
import cbor2
from . import image, model
from .archive import Archive, new_file
from .errors import USPPError, fail
from .hbo import MAGIC, Document

DOCUMENT = "paint/document.bin"
EDITS = "document/edits.cbor"
SAVED = dict(version=1, edits=EDITS)


class Node:
    """One stored object.

    node["label"] is a stored field, by name or position; every field works, known or not.
    node.name is a field whose meaning is known; node.known lists them for this type.
    """
    __slots__ = ("project", "document", "record")

    def __init__(self, project, document, record):
        for name, value in (("project", project), ("document", document), ("record", record)):
            object.__setattr__(self, name, value)

    id = property(lambda self: self.document.id(self.record))
    type = property(lambda self: self.document.type(self.record))
    kind = property(lambda self: model.TYPES.get(self.type, ("unknown",))[0])
    known = property(lambda self: {name: getattr(self, name) for name in self._paths})
    _paths = property(lambda self: model.TYPES.get(self.type, (None, {}))[1])

    @property
    def names(self):
        """Every field name in stored order, then added ones. A name can occur twice."""
        stored = [name for name, *_ in self.document.fields(self.record)]
        return stored + [name for name in self.project.edits.get(self.id, ()) if isinstance(name, str) and name not in stored]

    def _find(self, key):
        """The field's position and place; both None when the node has no such stored field."""
        fields = self.document.fields(self.record)
        if isinstance(key, int):
            return key, fields[key]
        found = [i for i, (name, *_) in enumerate(fields) if name == key]
        if len(found) > 1:
            fail("FIELD_AMBIGUOUS", f"{key!r} is stored more than once; use its position in names", node=self.id)
        return (found[0], fields[found[0]]) if found else (None, None)

    def __getitem__(self, key):
        position, field = self._find(key)
        if edits := self.project.edits.get(self.id):
            for name in (key,) if field is None else (position, field[0]):
                if name in edits:
                    return edits[name]
        if field is None:
            raise KeyError(key)
        return self.document.value(*field[1:], lambda record: Node(self.project, self.document, record))

    def __setitem__(self, key, value):
        """Edits are kept in the .uspp beside the original data, which never changes."""
        position, field = self._find(key)
        try:
            value = cbor2.loads(cbor2.dumps(value))  # Our own copy, and proof that it can be saved.
        except cbor2.CBOREncodeError as error:
            raise TypeError(f"Cannot store {type(value).__name__} in a project") from error
        edits = self.project.edits.setdefault(self.id, {})
        if field is not None:
            edits.pop(field[0], None)
        edits[key if field is None else position] = value

    def get(self, key, default=None):
        try:
            return self[key]
        except LookupError:
            return default

    def __contains__(self, key):
        return key in self.names

    def __iter__(self):
        return iter(self.names)

    def _owner(self, name):
        path = self._paths.get(name)
        if path is None:
            raise AttributeError(f"{self.type} has no known {name!r}")
        *parents, field = path.split(".")
        node = self
        for parent in parents:
            node = node.get(parent) if node is not None else None
        return node, field

    def __getattr__(self, name):
        node, field = self._owner(name)
        value = node.get(field) if node is not None else None
        if name == "channels" and value is not None and not isinstance(value, list):
            return model.channels(node._find(field)[1][1], value)
        return value

    def __setattr__(self, name, value):
        node, field = self._owner(name)
        if node is None or name == "channels":
            raise AttributeError(f"{name!r} cannot be set here; set the stored field instead")
        node[field] = value

    def __dir__(self):
        return [*super().__dir__(), *self._paths]

    def __eq__(self, other):
        return isinstance(other, Node) and (self.document, self.record) == (other.document, other.record)

    def __hash__(self):
        return hash((id(self.document), self.record))

    def __repr__(self):
        return f"<{self.type} {self.id}>"


class Asset:
    """A stored dataset, whether or not its format is understood."""
    def __init__(self, project, path):
        self.project, self.id, self.info = project, path, project.archive.datasets[path]

    @property
    def kind(self):
        if self.id.endswith(".assbin"):
            return "mesh"
        stored = self.id.startswith("resources/") and "/.alg_meta/" not in self.id and self.id.endswith(".image")
        return "image" if stored else "data"

    def read(self):
        return self.project.archive.read_dataset(self.id)

    @property
    def tiles(self):
        """For an image made of tiles: ((x, y), Asset or None) for each. Otherwise None."""
        raw, assets = self.read(), self.project.archive.datasets
        if raw[:8] != image.TILES:
            return None
        paths = [(place, f"{self.id.rpartition('/')[0]}/{name}") for place, name in image.parse_tiles(raw)]
        return [(place, Asset(self.project, path) if path in assets else None) for place, path in paths]

    def image(self):
        """The stored pixels. A tiled image has none of its own; use its tiles."""
        return image.decode(self.read(), self.project.archive.limits)

    def export(self, output, format="raw", alpha=None):
        """Write the stored bytes (raw), the decoded pixels, or a png to a new file."""
        if format not in ("raw", "png", "pixels"):
            raise ValueError("format must be raw, png or pixels")
        if format != "raw":
            decoded = self.image()
            chunks = [decoded.pixels if format == "pixels" else decoded.to_png(alpha)]
        else:
            chunks = self.project.archive.chunks(self.info.get("data_file"))
        with new_file(output) as stream:
            stream.writelines(chunks)
        return Path(output).absolute()


class Project:
    """An open .uspp, or a .spp when given a Converter. Use it in a with block, from one thread."""
    def __init__(self, path, *, converter=None, **options):
        self._resources, self._documents, self._urls = ExitStack(), {}, None
        self.edits = {}  # Node id -> {field position, or name when added: value}.
        self.problems = []  # Datasets that could not be decoded while listing nodes.
        try:
            if Path(path).suffix.lower() == ".spp":
                if converter is None:
                    fail("CONVERTER_MISSING", "Opening a .spp needs a Converter")
                path = self._resources.enter_context(converter.packed(path, options.get("cancel")))
            self.archive = self._resources.enter_context(Archive(path, **options))
            if "authored_document" in self.archive.manifest:
                if self.archive.manifest["authored_document"] != SAVED:
                    fail("EDITS_UNSUPPORTED", "The saved edits use an unsupported format")
                self.edits = self._load_edits(self.archive.read(EDITS, self.archive.limits.max_json_bytes))
        except BaseException:
            self.close()
            raise

    def _load_edits(self, raw):
        try:
            saved = cbor2.loads(raw, max_depth=self.archive.limits.max_depth, allow_duplicate_keys=False)
            if saved["version"] == 1 and all(isinstance(key, str) or key >= 0 for node in saved["nodes"].values() for key in node.keys()):
                return saved["nodes"]
        except (cbor2.CBORDecodeError, LookupError, TypeError, AttributeError):
            pass
        fail("EDITS_INVALID", "The edits are malformed or nested too deeply", member=EDITS)

    @property
    def version(self):
        """The Painter version that saved the project, such as "12.1", or None."""
        created = self.archive.manifest.get("created_version") or {}
        return f"{created['major']}.{created.get('minor') or 0}" if "major" in created else None

    @property
    def edited(self):
        return any(self.edits.values())

    def _document(self, dataset):
        """The dataset's objects, or None when it holds something else."""
        if dataset not in self._documents:
            archive, head = self.archive, next(self.archive.chunks(self.archive.member(dataset)), b"")
            self._documents[dataset] = Document(archive.read_dataset(dataset), dataset, archive.limits, archive.cancel) if (
                head[:4] == MAGIC or archive.datasets[dataset].get("is_hbo")) else None
        return self._documents[dataset]

    def node(self, identity=DOCUMENT):
        """Find a node by its id, which stays the same in every session, or a dataset's first node."""
        dataset, _, place = identity.rpartition("@") if ":object:" in identity else (identity, None, None)
        document = self._document(dataset)
        record = None if document is None else document.find(place) if place else 0
        if record is None:
            fail("NODE_MISSING", "The project has no such node", node=identity)
        return Node(self, document, record)

    @property
    def root(self):
        return self.node()

    def _nodes(self, types=None, datasets=(DOCUMENT,)):
        for dataset in datasets:
            try:
                document = self._document(dataset)
            except USPPError as error:
                if error.stops or dataset == DOCUMENT:
                    raise
                if dataset not in [problem.where.get("dataset") for problem in self.problems]:
                    self.problems.append(error)
                continue
            for record in document.objects(types) if document else ():
                yield Node(self, document, record)

    @property
    def texture_sets(self):
        return list(self._nodes(model.of_kind("texture_set")))

    @property
    def layers(self):
        """Every layer and group at any depth, in stored order."""
        return list(self._nodes(model.of_kind("layer", "group")))

    @property
    def strokes(self):
        return self._nodes(model.of_kind("stroke"))

    @property
    def nodes(self):
        """Every object in every dataset. Datasets that cannot be decoded are added to problems."""
        return self._nodes(datasets=self.archive.datasets)

    @property
    def references(self):
        """Every node that names an image, material, shader or similar in its resource."""
        return (node for node in self._nodes(model.REFERENCES, self.archive.datasets) if node.resource)

    @property
    def assets(self):
        return [Asset(self, path) for path in self.archive.datasets]

    def asset(self, identifier):
        """Find an asset by its dataset path, or by the resource a node refers to."""
        datasets = self.archive.datasets
        if identifier not in datasets:
            if self._urls is None:
                self._urls = image.parse_resources(self.archive.read_dataset("resources.toc")) if "resources.toc" in datasets else []
            path = "resources/" + identifier.rpartition("?version=")[2]
            if ("Alg::ResourceImage", identifier) not in self._urls or path not in datasets:
                fail("ASSET_MISSING", "This asset is not stored in the project", asset=identifier)
            identifier = path
        return Asset(self, identifier)

    def save(self, output):
        """Write a new .uspp holding the original data and the edits."""
        if not self.edited:
            return self.archive.write(output)
        edits = cbor2.dumps(dict(version=1, nodes=self.edits))
        self._load_edits(edits)  # Never save what could not be opened again.
        manifest = json.dumps(self.archive.manifest | dict(authored_document=SAVED)).encode()
        return self.archive.write(output, {"manifest.json": manifest, EDITS: edits})

    def close(self):
        self._resources.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
