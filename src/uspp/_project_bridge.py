"""Language-neutral project values. Source interpretation stays in Project."""
from array import array
import io
import sys
import cbor2

from .diagnostics import USPPError
from .project import Node, Values, NativeValue
from .writer import _LimitedWriter
from .models import plain, ExportPolicy


def encode(value, limit, check):
    output = io.BytesIO()
    cbor2.dump(value, _LimitedWriter(output, limit, check),
               encoders={Node:_encode_reference, Values:_encode_reference, NativeValue:_encode_reference})
    return output.getvalue()


def _encode_reference(encoder, item):
    encoder.encode(value(item))


def describe(node):
    if isinstance(node, Values):
        return dict(kind="array", id=node.id, count=len(node))
    try:
        name = node.name
    except USPPError as error:
        if error.diagnostic.code != "PROJECT_PROPERTY_AMBIGUOUS":
            raise
        name = None
    return dict(kind="node", id=node.id, name=name, feature_kind=node.kind,
                native_type=node.native_type, dataset=node.dataset)


def value(item):
    if isinstance(item, (Node, Values)):
        return describe(item)
    if isinstance(item, NativeValue):
        return dict(kind="native", raw=bytes(item), metadata=item.native)
    return dict(kind="value", value=item)


def request(project, operation, request):
    if operation == 'project_assets':
        start, count = request.get('start', 0), request.get('count', 256)
        if type(start) is not int or start < 0 or type(count) is not int or not 1 <= count <= 1024:
            raise ValueError('Asset pages require start >= 0 and 1 <= count <= 1024')
        assets = project.assets
        return dict(start=start, count=len(assets), assets=[asset.to_dict() for asset in assets[start:start+count]])
    if operation == 'project_asset':
        asset = project.asset(request['id'])
        result = asset.to_dict()
        if request.get('assimp_library') is not None:
            from .assets import mesh_formats
            result['mesh_formats'] = mesh_formats(request['assimp_library'])
        return result
    if operation == 'project_asset_export':
        options = dict(request)
        asset = project.asset(options.pop('id'))
        options['policy'] = ExportPolicy(**options.pop('policy', {}))
        asset.export(**options)
        return None
    if operation == "project_info":
        problems = {d.dataset: d for d in project.diagnostics}
        datasets = []
        for dataset in project.archive.iter_datasets():
            indexed = project._index.streams.get(dataset.path)
            problem = problems.get(dataset.path)
            datasets.append(dict(path=dataset.path, size=dataset.size,
                status=indexed["status"] if indexed else "unavailable" if problem else "uninspected",
                diagnostics=[d.to_dict() for d in indexed["diagnostics"]] if indexed else [problem.to_dict()] if problem else []))
        return dict(source_version=plain(project.archive.manifest.get("created_version")),
                    datasets=datasets, diagnostics=[d.to_dict() for d in project.diagnostics],
                    authored_properties=sum(len(v) for v in project._edits.values()))
    if operation == "project_nodes":
        return [describe(node) for node in project.read_nodes(**request)]
    node = project.get(request["id"]) if request.get("id") else project.root
    if node is None:
        raise USPPError("PROJECT_ROOT_UNAVAILABLE", "Project has no decoded document root", category="unsupported")
    if operation == 'project_view':
        return node.view(stack=project.get(request['stack']) if request.get('stack') else None)
    if operation == 'project_related':
        return value(node.related(request['relation']))
    if operation == "project_get":
        if "property" in request:
            if not isinstance(node, Node):
                raise TypeError("Properties belong to project nodes, not arrays")
            return value(node.get(request["property"]))
        result = describe(node)
        if isinstance(node, Node):
            result["fields"] = [dict(name=f["name"] if isinstance(f["name"], str) else None,
                                     native_name=f["name"] if isinstance(f["name"], bytes) else None,
                                     index=i) for i, f in enumerate(node._native["fields"])]
            result["added"] = [name for name in project._edits.get(node.id, {}) if isinstance(name, str)]
        return result
    if operation == "project_set":
        if not isinstance(node, Node):
            raise TypeError("Select a project node for property edits")
        if "name" in request:
            node.name = request["name"]
        else:
            node.set(request["property"], request["value"])
        return None
    start, count = request.get("start", 0), request.get("count", 1024)
    if type(start) is not int or start < 0 or type(count) is not int or not 1 <= count <= 1024:
        raise ValueError("Value pages require start >= 0 and 1 <= count <= 1024")
    if operation == "project_array":
        if not isinstance(node, Values):
            raise TypeError("Select a project array")
        return dict(start=start, count=len(node), values=[value(item) for item in node[start:start+count]])
    if operation == "project_samples":
        if not isinstance(node, Node):
            raise TypeError("Select a stroke node for sample blocks")
        block = node.read_samples(start, count)
        def samples(values):
            if values is None:
                return None
            if sys.byteorder != "little":
                values = array('f', values)
                values.byteswap()
            return values.tobytes()
        return dict(start=start, count=len(block.positions)//block.dimensions,
                    dimensions=block.dimensions, coordinate_space=block.coordinate_space,
                    component_format="float32_le", positions=samples(block.positions),
                    pressure=samples(block.pressure), tilt=samples(block.tilt))
    raise ValueError("Unknown project operation")
