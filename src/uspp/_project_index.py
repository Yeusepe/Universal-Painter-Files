"""Private disk index built by the existing native visitor, not another decoder."""
from pathlib import Path
import sqlite3
import cbor2

from .diagnostics import fail


class ProjectIndex:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.db = sqlite3.connect(self.directory / "index.sqlite", check_same_thread=False)
        try:
            self.db.executescript("""
            CREATE TABLE nodes(id INTEGER PRIMARY KEY, dataset TEXT, kind TEXT,
                offset INTEGER, occurrence INTEGER, type TEXT, data BLOB,
                UNIQUE(dataset, kind, offset, occurrence));
            CREATE INDEX types ON nodes(type, dataset, offset);
            CREATE TABLE items(owner INTEGER, position INTEGER, child INTEGER, data BLOB,
                PRIMARY KEY(owner, position));
            """)
        except BaseException:
            self.db.close()
            raise
        self.streams = {}

    def load(self, archive, dataset, policy, cancel):
        if dataset in self.streams:
            return self.streams[dataset]
        collisions = {}
        def visit(node):
            if node["kind"] not in ("object", "array"):
                return node
            body = dict(node)
            items = body.pop("items", None)
            if items is not None:
                body["count"] = len(items)
            encoded = cbor2.dumps(body)
            location = (node["kind"], node["offset"])
            occurrence = collisions.get(location, -1) + 1
            while True:
                try:
                    cursor = self.db.execute("INSERT INTO nodes(dataset,kind,offset,occurrence,type,data) VALUES(?,?,?,?,?,?)",
                        (dataset, node["kind"], node["offset"], occurrence,
                         node.get("type_name") if isinstance(node.get("type_name"), str) else None, encoded))
                    break
                except sqlite3.IntegrityError:
                    # Zero-width registry array objects can share a source offset.
                    occurrence += 1
            if occurrence:
                collisions[location] = occurrence
            identity = cursor.lastrowid
            if items is not None:
                self.db.executemany("INSERT INTO items VALUES(?,?,?,?)", (
                    (identity, i, item["node_id"], None) if "node_id" in item else
                    (identity, i, None, cbor2.dumps(item))
                    for i, item in enumerate(items)))
            return {"node_id": identity}

        # Failure rolls back the entire stream, not just its last node.
        with self.db:
            result = archive.visit_dataset(dataset, visit, policy=policy, cancel=cancel)
            if result.status not in ("decoded", "not_hbo"):
                diagnostic = next(d for d in result.diagnostics if d.severity == "error")
                fail(diagnostic.code, diagnostic.message, category=diagnostic.category,
                     dataset=dataset, offset=diagnostic.offset)
            if result.status == "decoded":
                entry = dict(root=result.tree["node_id"], status=result.status, diagnostics=result.diagnostics)
            else:
                entry = dict(root=None, status=result.status, diagnostics=result.diagnostics)
        self.streams[dataset] = entry
        return entry

    def record(self, identity):
        row = self.db.execute("SELECT dataset,kind,offset,occurrence,type,data FROM nodes WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise KeyError(identity)
        return row

    def public_id(self, identity):
        dataset, kind, offset, occurrence, _, _ = self.record(identity)
        return f"{dataset}@{offset}:{kind}:{occurrence}"

    def close(self):
        self.db.close()
