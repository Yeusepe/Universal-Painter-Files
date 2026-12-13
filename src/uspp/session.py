"""The SDK as plain JSON commands: the command line runs one, `uspp serve` runs many."""
from itertools import islice
import math
from pathlib import Path
import threading
from .errors import fail
from .hbo import RawValue
from .project import Asset, Node, Project


def to_json(value):
    """Values JSON cannot hold become an object with one $ key; from_json() reads them back."""
    if isinstance(value, Node):
        return {"$node": value.id, "kind": value.kind} | ({"name": value.name} if "name" in value._paths else {})
    if isinstance(value, Asset):
        return dict(id=value.id, kind=value.kind, size=value.info.get("size"))
    if isinstance(value, (bytes, RawValue)):
        return {"$hex": bytes(value).hex()}
    if isinstance(value, float) and not math.isfinite(value):
        return {"$float": str(value)}
    if isinstance(value, int) and abs(value) >= 2**53:
        return {"$int": str(value)}
    if isinstance(value, (list, tuple)):
        return [to_json(item) for item in value]
    if isinstance(value, dict):
        if all(isinstance(key, str) and not key.startswith("$") for key in value):
            return {key: to_json(item) for key, item in value.items()}
        return {"$map": [[to_json(key), to_json(item)] for key, item in value.items()]}
    return value


def from_json(value):
    if isinstance(value, list):
        return [from_json(item) for item in value]
    if isinstance(value, dict):
        (key, item), *more = value.items() or [("", None)]
        if key.startswith("$") and not more:
            return {"$hex": bytes.fromhex, "$float": float, "$int": int, "$map": lambda pairs: dict(from_json(pairs))}[key](item)
        return {key: from_json(item) for key, item in value.items()}
    return value


class Session:
    """Keeps projects open between commands. A project is named by its file path."""
    COMMANDS = ("info", "list", "get", "edit", "save", "export", "plan", "convert", "close")

    def __init__(self, converter=None):
        self.converter, self.cancel, self._projects = converter, threading.Event(), {}

    def _open(self, file):
        path = Path(file).resolve()
        if path not in self._projects:
            self._projects[path] = Project(path, converter=self.converter, cancel=self.cancel)
        return self._projects[path]

    def _convertible(self, file):
        if self.converter is None:
            fail("CONVERTER_MISSING", "This needs uspp_tool; pass its location with --tool")
        if (project := self._projects.get(Path(file).resolve())) and project.edited:
            fail("CONVERSION_BLOCKED", "The project has SDK edits, which cannot be written into a .spp yet")
        return self.converter

    @staticmethod
    def _page(values, start, count, show=to_json):
        page = list(islice(values, start, start + count + 1))
        return dict(items=[show(value) for value in page[:count]], more=len(page) > count)

    @staticmethod
    def _show(node):
        """A node in full. Lists are given by length; get() with their path reads them."""
        def brief(value):
            return {"$list": len(value)} if isinstance(value, list) and any(isinstance(v, (Node, list)) for v in value) else to_json(value)
        if not isinstance(node, Node):
            return to_json(node)
        names = node.names
        fields = [[name, brief(node[i if names.count(name) > 1 else name])] for i, name in enumerate(names)]
        return to_json(node) | dict(type=node.type, fields=fields, known={name: brief(value) for name, value in node.known.items()})

    def info(self, file: str, verify: bool = False):
        """Show a project's version, or check all of its data with verify."""
        project = self._open(file)
        problems = [problem.to_dict() for problem in project.archive.problems()] if verify else []
        return dict(version=project.version, edited=project.edited, problems=problems)

    def list(self, file: str, what: str, start: int = 0, count: int = 100, full: bool = False):
        """List texture_sets, layers, strokes, nodes, references or assets."""
        if what not in ("texture_sets", "layers", "strokes", "nodes", "references", "assets"):
            raise ValueError(f"Cannot list {what!r}")
        return self._page(getattr(self._open(file), what), start, count, self._show if full else to_json)

    def get(self, file: str, node: str = "", path: tuple = (), start: int = 0, count: int = 100):
        """Read a node, or follow a path of field names and list positions from it."""
        project = self._open(file)
        value = project.node(node) if node else project.root
        for step in path:
            value = value[step]
        return self._page(value, start, count) if isinstance(value, list) else self._show(value)

    def edit(self, file: str, node: str, field: object, value: object, output: str = ""):
        """Change or add a field, and save the project when given an output."""
        project = self._open(file)
        project.node(node)[field] = from_json(value)
        return self.save(file, output) if output else dict(edited=True)

    def save(self, file: str, output: str):
        """Write the project and its edits to a new .uspp file."""
        return dict(output=str(self._open(file).save(output)))

    def export(self, file: str, asset: str, output: str, format: str = "raw", alpha: str = ""):
        """Write an asset to a new file as raw bytes, pixels or png."""
        return dict(output=str(self._open(file).asset(asset).export(output, format, alpha)))

    def plan(self, file: str, target: str):
        """Show what converting to a Painter version would lose."""
        return vars(self._convertible(file).plan(file, target, cancel=self.cancel))

    def convert(self, file: str, output: str, target: str = "", allow_lossy: bool = False):
        """Convert to a .uspp, or to a .spp for a Painter version."""
        plan = self._convertible(file).convert(file, output, target, allow_lossy=allow_lossy, cancel=self.cancel)
        return dict(output=output, losses=plan.losses if plan else [])

    def close(self, file: str = ""):
        """Close one project, or all of them, discarding edits that were not saved."""
        for path in [Path(file).resolve()] if file else list(self._projects):
            if path in self._projects:
                self._projects.pop(path).close()
