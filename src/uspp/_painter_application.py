"""SDK-owned code executed in Painter's private remote-script namespace."""
import hashlib
import json
import os
import sys


def expected_images(scope):
    return [dict(channel=channel, tile=tile,
                 filename="uspp_%s_%s.png" % (channel, "single" if tile is None else tile))
            for channel in scope["channels"] for tile in scope["tiles"]]


def export_config(request, root):
    scope, settings = request["scope"], request["settings"]
    maps = []
    for channel in scope["channels"]:
        components = "RGB" if channel in ("base_color", "normal") else "L"
        maps.append(dict(fileName="uspp_%s_%s" % (channel, "single" if scope["tiles"] == [None] else "$udim"),
            channels=[dict(destChannel=c, srcChannel=c, srcMapType="documentMap",
                           srcMapName="baseColor" if channel == "base_color" else channel) for c in components],
            parameters=dict(fileFormat="png", bitDepth=str(settings["bit_depth"]), dithering=False,
                            sizeLog2=[settings["resolution_log2"]] * 2,
                            paddingAlgorithm=settings["padding"], dilationDistance=settings["dilation"])))
    filters = dict(outputMaps=[item["fileName"] for item in maps])
    if scope["tiles"] != [None]:
        filters["uvTiles"] = [[(tile - 1001) % 10 + 1, (tile - 1001) // 10 + 1] for tile in scope["tiles"]]
    return dict(exportPath=request["images"], exportShaderParams=False, defaultExportPreset="uspp-explicit-channels",
                exportPresets=[dict(name="uspp-explicit-channels", maps=maps)],
                exportList=[dict(rootPath=root, filter=filters)])


def _same_path(left, right):
    return isinstance(left, str) and os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _require(condition, code):
    if not condition:
        raise RuntimeError(code)


def _native_binding(request):
    digest, size = hashlib.sha256(), 0
    with open(request["native_path"], "rb") as source:
        while True:
            chunk = source.read(1024**2)
            if not chunk:
                break
            size += len(chunk)
            _require(size <= request["native"]["size"], "PAINTER_NATIVE_CHANGED")
            digest.update(chunk)
    _require(size == request["native"]["size"] and digest.hexdigest() == request["native"]["sha256"], "PAINTER_NATIVE_CHANGED")


def _texture_paths(value, expected_group, request):
    _require(isinstance(value, dict) and list(value) == [expected_group], "PAINTER_OUTPUT_SCOPE")
    paths = value[expected_group]
    expected = [os.path.join(request["images"], item["filename"]) for item in expected_images(request["scope"])]
    _require(isinstance(paths, list) and len(paths) == len(expected) and all(isinstance(p, str) for p in paths), "PAINTER_OUTPUT_SCOPE")
    actual = [os.path.normcase(os.path.normpath(p)) for p in paths]
    _require(len(set(actual)) == len(actual) and set(actual) == {os.path.normcase(os.path.normpath(p)) for p in expected}, "PAINTER_OUTPUT_SCOPE")


def _capture_action(request):
    import substance_painter
    import substance_painter.project as project
    import substance_painter.export as export
    import substance_painter.js as js

    _require(os.getpid() == request["pid"] and any(_same_path(os.path.abspath(sys.executable), name) for name in request["executable_names"]), "PAINTER_IDENTITY_MISMATCH")
    version = str(js.evaluate("alg.version.painter"))
    action = request["action"]
    if action == "open":
        _require(not project.is_open(), "PAINTER_PROJECT_ALREADY_OPEN")
        _native_binding(request)
        project.open(request["native_path"])
        return dict(open_dispatched=True)
    _require(project.is_open() and _same_path(project.file_path(), request["native_path"]), "PAINTER_PROJECT_MISMATCH")
    ready = not project.is_busy() and project.is_in_edition_state()
    if action == "state":
        return dict(ready=bool(ready))
    _require(action == "export" and ready, "PAINTER_NOT_READY")
    _require(not project.needs_saving(), "PAINTER_PROJECT_MODIFIED")
    _native_binding(request)
    import substance_painter.textureset as textureset
    selector, scope = request["selector"], request["scope"]
    texture_set = textureset.TextureSet.from_name(selector["material_name"])
    name = texture_set.name
    name = name() if callable(name) else name
    _require(name == selector["material_name"], "PAINTER_MATERIAL_MISMATCH")
    stacks = texture_set.all_stacks()
    _require(len(stacks) == selector["source_stack_count"], "PAINTER_STACK_MISMATCH")
    layered = texture_set.is_layered_material()
    if layered:
        matches = [s for s in stacks if s.name() == selector["stack_label"]]
        _require(selector["stack_label"] is not None and len(matches) == 1, "PAINTER_STACK_MISMATCH")
        stack = matches[0]
        stack_name = stack.name()
        root = name + "/" + stack_name
    else:
        _require(len(stacks) == 1 and scope["stack_index"] == 0, "PAINTER_STACK_MISMATCH")
        stack, stack_name, root = stacks[0], "", name
    _require(bool(texture_set.has_uv_tiles()) == (scope["tiles"] != [None]), "PAINTER_TILE_MODE_MISMATCH")
    available = [c.name for c in stack.all_channels()]
    names = dict(base_color="BaseColor", roughness="Roughness", metallic="Metallic", normal="Normal", height="Height")
    _require(all(available.count(names[c]) == 1 for c in scope["channels"]), "PAINTER_CHANNEL_MISSING")
    config = export_config(request, root)
    predicted = export.list_project_textures(config)
    _texture_paths(predicted, (name, stack_name), request)
    _require(not os.listdir(request["images"]), "PAINTER_OUTPUT_EXISTS")
    result = export.export_project_textures(config)
    _require(result.status == export.ExportStatus.Success, "PAINTER_EXPORT_INCOMPLETE")
    _texture_paths(result.textures, (name, stack_name), request)
    _require(project.is_open() and _same_path(project.file_path(), request["native_path"]) and not project.needs_saving(), "PAINTER_PROJECT_MODIFIED")
    _native_binding(request)
    return dict(application_version=version, python_api_version=str(substance_painter.__version__),
                root_path=root, available_channels=available, export_status="Success", images=expected_images(scope))


def run_application_request(request):
    try:
        value = dict(request_id=request["request_id"], result=_capture_action(request))
    except Exception as error:
        value = dict(request_id=request["request_id"], error=type(error).__name__ + ": " + str(error)[:512])
    with open(request["reply_path"], "x", encoding="utf-8") as output:
        json.dump(value, output, ensure_ascii=True, allow_nan=False)
