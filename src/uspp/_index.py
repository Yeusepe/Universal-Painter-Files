"""A temporary SQLite store for decoded nodes, so long stroke histories stay on disk."""
import sqlite3
import cbor2
from .codecs.hbo import decode_hbo, is_hbo
from .errors import USPPError, fail


class Index:
    def __init__(self, directory):
        self.db = sqlite3.connect(directory / "index.sqlite")
        self.db.executescript("""
            CREATE TABLE nodes(id INTEGER PRIMARY KEY, dataset TEXT, kind TEXT,
                offset INTEGER, occurrence INTEGER, type TEXT, data BLOB,
                UNIQUE(dataset, kind, offset, occurrence));
            CREATE INDEX types ON nodes(type, dataset, offset);
            CREATE TABLE items(owner INTEGER, position INTEGER, child INTEGER, data BLOB,
                PRIMARY KEY(owner, position));
            """)
        self.roots = {}

    def load(self, archive, dataset):
        """Index one dataset once; return its root id, or None when it is not HBO."""
        if dataset in self.roots:
            return self.roots[dataset]
        with archive.open_dataset(dataset) as stream:
            hbo = is_hbo(stream.read(4))
        if not hbo:
            if archive.datasets[dataset].metadata.get("is_hbo") is True:
                fail("HBO_BAD_MAGIC", "Dataset is marked HBO but has no HBO magic", dataset=dataset, offset=0)
            self.roots[dataset] = None
            return None
        collisions = {}

        def store(node):
            if node["kind"] not in ("object", "array"):
                return node
            items = node.pop("items", None)
            if items is not None:
                node["count"] = len(items)
            location, name = (node["kind"], node["offset"]), node.get("type_name")
            data = cbor2.dumps(node)
            occurrence = collisions.get(location, 0)
            while True:
                try:
                    identity = self.db.execute(
                        "INSERT INTO nodes(dataset,kind,offset,occurrence,type,data) VALUES(?,?,?,?,?,?)",
                        (dataset, *location, occurrence, name if isinstance(name, str) else None, data)).lastrowid
                    break
                except sqlite3.IntegrityError:  # Zero-width registry objects share one source offset.
                    occurrence += 1
                    collisions[location] = occurrence + 1
            self.db.executemany("INSERT INTO items VALUES(?,?,?,?)", (
                (identity, i, item.get("node_id"), None if "node_id" in item else cbor2.dumps(item))
                for i, item in enumerate(items or ())))
            return {"node_id": identity}

        try:
            with self.db:  # A failed decode leaves nothing behind.
                document = decode_hbo(archive.read_dataset(dataset), visitor=store, limits=archive.limits, cancel=archive.cancel)
        except USPPError as error:
            d = error.diagnostic
            raise USPPError(d.code, d.message, category=d.category, dataset=dataset, offset=d.offset) from error
        self.roots[dataset] = document.tree["node_id"]
        return self.roots[dataset]

    def close(self):
        self.db.close()
