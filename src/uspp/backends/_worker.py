"""Private worker protocol. Run only through LegacyBackend, never from an archive."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import itertools
import json
import math
import os
from pathlib import Path
import struct
import sys


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _limits(policy):
    if os.name != "nt":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (policy["max_memory_bytes"], policy["max_memory_bytes"]))
        resource.setrlimit(resource.RLIMIT_FSIZE, (policy["max_temp_bytes"], policy["max_temp_bytes"]))


def _load_engine(path):
    spec = importlib.util.spec_from_file_location("uspp_legacy_engine", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if getattr(module, "SDK_ADAPTER_PROTOCOL", None) != 1:
        fail("BACKEND_CONTRACT", "Backend must provide SDK_ADAPTER_PROTOCOL=1 strict isolation support", category="backend")
    return module


def _native_inventory(path, policy):
    import h5py
    import numpy as np
    def atomic(datatype, dtype):
        if dtype.metadata:
            return False
        canonical = h5py.h5t.py_create(dtype)
        if hasattr(datatype, 'get_order') and hasattr(canonical, 'set_order'):
            order = datatype.get_order()
            if order in (h5py.h5t.ORDER_LE, h5py.h5t.ORDER_BE):
                canonical.set_order(order)
        return datatype.equal(canonical)
    seen, result, count = set(), {}, 0
    with h5py.File(path, "r") as hf:
        pending = [("", hf)]
        while pending:
            name, obj = pending.pop()
            count += 1
            if count > 100_000:
                fail("NATIVE_ENTRY_LIMIT", "Native HDF5 object limit exceeded", category="policy")
            address = h5py.h5o.get_info(obj.id).addr
            if address in seen:
                fail("NATIVE_LINK_UNSUPPORTED", "Aliased or cyclic native hard links are unsupported", category="unsupported")
            seen.add(address)
            for key in obj.attrs:
                attr = obj.attrs.get_id(key)
                if (attr.dtype.kind not in "biuf" or not atomic(attr.get_type(), attr.dtype)
                        or math.prod(attr.shape) * attr.dtype.itemsize > policy["max_result_bytes"]):
                    fail("NATIVE_ATTRIBUTE_UNSUPPORTED", "Native attribute representation needs a preservation codec", category="unsupported")
                if attr.dtype.kind == "f" and not np.isfinite(obj.attrs[key]).all():
                    fail("NATIVE_ATTRIBUTE_UNSUPPORTED", "Non-finite native attributes need a preservation codec", category="unsupported")
            if isinstance(obj, h5py.Group):
                for child_name in obj:
                    if not isinstance(obj.get(child_name, getlink=True), h5py.HardLink):
                        fail("NATIVE_LINK_UNSUPPORTED", "External and soft native links are not followed", category="unsupported")
                    child = obj[child_name]
                    pending.append((f"{name}/{child_name}".lstrip("/"), child))
            else:
                if obj.is_virtual or obj.external:
                    fail("NATIVE_EXTERNAL_STORAGE", "Virtual/external HDF5 storage is not followed", category="unsupported")
                if obj.dtype.kind not in "biuf" or obj.dtype.fields or obj.shape is None or not atomic(obj.id.get_type(), obj.dtype):
                    fail("NATIVE_DTYPE_UNSUPPORTED", "Native dataset dtype/layout is unsupported", category="unsupported")
                if obj.dtype.kind == "f" and obj.fillvalue is not None and not np.isfinite(obj.fillvalue):
                    fail("NATIVE_FILLVALUE_UNSUPPORTED", "Non-finite native fill values need a preservation codec", category="unsupported")
                if obj.nbytes > policy["max_temp_bytes"]:
                    fail("NATIVE_SIZE_LIMIT", "Native dataset exceeds the temporary storage budget", category="policy")
                result[name] = dict(dtype=str(obj.dtype), shape=list(obj.shape), size=int(obj.nbytes))
    return result


def _structure(archive):
    import numpy as np
    tree = plain(archive.read_json("structure.json"))
    groups = plain(archive.read_json("groups.json"))
    metadata = plain(archive.read_json("metadata.json"))
    datasets = {d.path: d for d in archive.iter_datasets()}
    found, group_paths = {}, set()
    pending = [(tree, "", 0)]
    while pending:
        node, path, depth = pending.pop()
        if depth > 64 or not isinstance(node, dict):
            fail("NATIVE_STRUCTURE", "Native hierarchy is invalid or too deep")
        if node.get("path") != (path or "/"):
            fail("NATIVE_STRUCTURE", "Native hierarchy path disagrees with its parent", dataset=path)
        if node.get("type") == "group":
            group_paths.add(path)
            info = groups.get(path, {}) if path else metadata
            attrs = info.get("attributes", {}) if path else info.get("root_attributes", {})
            hints = info.get("attributes_dtypes", {}) if path else info.get("root_attributes_dtypes", {})
            if not isinstance(attrs, dict) or any(k not in hints for k in attrs):
                fail("NATIVE_ATTRIBUTE_METADATA", "Group/root attribute dtype information is missing", category="unsupported", dataset=path)
            if set(node.get("attributes", ())) != set(attrs):
                fail("NATIVE_STRUCTURE", "Native group attribute inventories disagree", dataset=path)
            children = node.get("children", {})
            if not isinstance(children, dict):
                fail("NATIVE_STRUCTURE", "Native hierarchy children must be an object")
            for name, child in children.items():
                if not name or "/" in name or name in (".", ".."):
                    fail("NATIVE_STRUCTURE", "Native child names must be single path components")
                pending.append((child, f"{path}/{name}".lstrip("/"), depth + 1))
        elif node.get("type") == "dataset":
            if path in found or path not in datasets:
                fail("NATIVE_STRUCTURE", "Native hierarchy and dataset inventory disagree", dataset=path)
            data = datasets[path]
            shape, dtype = node.get("shape"), node.get("dtype")
            if not isinstance(shape, list) or any(type(v) is not int or v < 0 for v in shape):
                fail("NATIVE_SHAPE_UNSUPPORTED", "Null or invalid native dataspaces require a dedicated codec", category="unsupported", dataset=path)
            dt = np.dtype(dtype)
            if dt.kind not in "biuf" or dt.fields or math.prod(shape) * dt.itemsize != data.size:
                fail("NATIVE_DTYPE_UNSUPPORTED", "Native dtype/shape does not describe the original bytes", category="unsupported", dataset=path)
            props = data.metadata.get("creation_props", {})
            if props.get("shape") is not None and list(props["shape"]) != shape:
                fail("NATIVE_STRUCTURE", "Native creation shape and hierarchy shape disagree", dataset=path)
            if props.get("compression") not in (None, "gzip", "deflate", "lzf", "szip"):
                fail("NATIVE_FILTER_UNSUPPORTED", "Unknown native HDF5 filters are blocked", category="unsupported", dataset=path)
            attrs, hints = data.metadata.get("attributes", {}), data.metadata.get("attributes_dtypes", {})
            if set(node.get("attributes", ())) != set(attrs):
                fail("NATIVE_STRUCTURE", "Native dataset attribute inventories disagree", dataset=path)
            if any(key not in hints for key in attrs):
                fail("NATIVE_ATTRIBUTE_METADATA", "Dataset attribute dtype information is missing", category="unsupported", dataset=path)
            found[path] = node
        else:
            fail("NATIVE_STRUCTURE", "Native hierarchy node type is unsupported", category="unsupported")
    if set(found) != set(datasets):
        fail("NATIVE_STRUCTURE", "Native hierarchy does not cover every dataset")
    return found, group_paths, groups, metadata


class _TextCapture(io.StringIO):
    def __init__(self, limit):
        super().__init__()
        self.limit, self.used = limit, 0

    def write(self, text):
        self.used += len(text.encode("utf-8"))
        if self.used > self.limit:
            fail("BACKEND_RESULT_LIMIT", "Backend JSON analysis exceeds the result limit", category="policy")
        return super().write(text)


def _source_semantics(stream, source_schema, profile):
    known = dict(source_schema)
    for step in profile.steps:
        for name, fields in step.schema.items():
            known[name] = list(set(known.get(name, ())) | set(fields))
    dropped = set(profile.blacklist)
    pending = [stream.tree]
    while pending:
        node = pending.pop()
        if node["kind"] == "object":
            name = node["type_name"]
            if not isinstance(name, str) or name not in known and name not in dropped and name not in profile.type_rename:
                fail("UNKNOWN_SEMANTICS", "Source object type has no verified source/profile mapping", category="unsupported", dataset=stream.dataset, offset=node["offset"])
            stage_types = [name]
            for step in profile.steps:
                stage_types.append(step.type_rename.get(stage_types[-1], stage_types[-1]))
            known_fields = set().union(*(known.get(stage, ()) for stage in stage_types))
            for field in node["fields"]:
                field_name = field["name"]
                pair = f"{name}.{field_name}"
                mapped = False
                if field_name not in known_fields:
                    for step, stage in zip(profile.steps, stage_types):
                        stage_pair = f"{stage}.{field_name}"
                        if any(stage_pair in table or field_name in table for table in (
                                step.field_rename, step.field_retype, step.field_rekind, step.field_value_transform)):
                            mapped = True
                            break
                if name not in dropped and (not isinstance(field_name, str) or field_name not in known_fields and pair not in dropped and not mapped):
                    fail("UNKNOWN_SEMANTICS", "Source field has no verified source/profile mapping", category="unsupported", dataset=stream.dataset, offset=field["value"]["offset"])
                pending.append(field["value"])
        elif node["kind"] == "array":
            pending.extend(node["items"])


def _analyze(tool, source, target, request):
    diagnostics, losses, streams = [], [], []
    policy = request["policy"]
    with Archive.open(source, policy=ArchivePolicy(**request["archive_policy"])) as archive:
        archive._ensure_unedited()
        archive._ensure_supported()
        report = archive.validate(verify_payloads=True, verify_hashes=True)
        diagnostics.extend(d.to_dict() for d in report.diagnostics)
        metadata = plain(archive.read_json("metadata.json"))
        try:
            created = tool.created_version_of(plain(archive.manifest), metadata)
        except (TypeError, ValueError):
            fail("SOURCE_VERSION_INVALID", "Native source version metadata is malformed")
        if not created:
            fail("SOURCE_VERSION_REQUIRED", "Native conversion requires an explicit saved source version", category="unsupported")
        source_label = tool.ver_label(*created)
        if "projectsettings.ini" in archive._dataset_map:
            from spp_extractor import _parse_project_settings, _painter_version
            actual = _painter_version(_parse_project_settings(archive.read_dataset("projectsettings.ini")))
            for declared in (plain(archive.manifest).get("created_version"), metadata.get("painter_version")):
                if actual and isinstance(declared, dict) and any(
                        key in declared and int(declared[key]) != actual.get(key) for key in ("major", "minor", "patch")):
                    diagnostics.append(Diagnostic("SOURCE_VERSION_MISMATCH", "Container version metadata disagrees with the saved project settings").to_dict())
        direction, supported = tool.resolve_direction(source_label, target)
        base = dict(direction=direction, supported=supported, source_version=source_label,
                    source_revision=tool.source_revision_of(plain(archive.manifest), metadata), target_version=target,
                    lossy=direction == "downgrade", lost_features=[], raster_requests=[], validation=report.to_dict(),
                    coverage="preflight_blocked; visual_fidelity_not_evaluated", stream_inspection=[])
        try:
            nodes, _, _, _ = _structure(archive)
        except USPPError as exc:
            diagnostics.append(exc.diagnostic.to_dict())
            return dict(analysis=base, losses=[], native_losses=[], diagnostics=diagnostics)
        inspected = list(archive.iter_decoded(policy=DecodePolicy(**request["decode_policy"]))) if direction == "downgrade" else []
        early = [s for s in inspected if s.status not in ("decoded", "not_hbo")]
        if early or direction == "downgrade" and len(inspected) != len(nodes) or not report.valid or not supported:
            for stream in early:
                diagnostics.extend(d.to_dict() for d in stream.diagnostics)
            if direction == "downgrade" and len(inspected) != len(nodes):
                diagnostics.append(Diagnostic("ANALYSIS_INCOMPLETE", "Not every dataset could be inspected", category="policy").to_dict())
            if not supported:
                diagnostics.append(Diagnostic("TARGET_UNSUPPORTED", "No verified migration path exists", category="unsupported").to_dict())
            base["stream_inspection"] = [dict(dataset=s.dataset, status=s.status) for s in inspected if s.status != "not_hbo"]
            return dict(analysis=base, losses=[], native_losses=[], diagnostics=diagnostics)
        capture = _TextCapture(policy["max_result_bytes"])
        with contextlib.redirect_stdout(capture):
            code = tool.cmd_plan(argparse.Namespace(uspp=str(source), target=target))
        if code:
            fail("BACKEND_ANALYSIS", "The engine could not plan this source/target", category="backend")
        analysis = json.loads(capture.getvalue())
        for error in analysis.get("migration_errors", []):
            diagnostics.append(Diagnostic("MIGRATION_UNRESOLVED", error["message"],
                category="unsupported", dataset=error["dataset"]).to_dict())
        if not analysis.get("supported"):
            diagnostics.append(Diagnostic("TARGET_UNSUPPORTED", "No verified migration path exists", category="unsupported").to_dict())
        downgrade = analysis["direction"] == "downgrade"
        losses.extend(analysis.get("lost_features", []))
        represented = {"manifest.json", "metadata.json", "datasets.json", "structure.json", "groups.json", "raster/manifest.json"}
        represented.update(d.data_file for d in archive.iter_datasets())
        represented.update(d.metadata.get("decoded_file") for d in archive.iter_datasets())
        represented.update(a.archive_path for a in archive.iter_rasters())
        extras = [m.name for m in archive.iter_members() if not m.is_directory and m.name not in represented]
        analysis["unrepresented_members"] = extras
        if downgrade:
            from lib import migration_profile
            profile = migration_profile.load(f"v{analysis['source_version']}_to_v{target}")
            analysis["effective_saved_version"] = profile.data.get("to")
            analysis["profile_sha256"] = _hash(_canonical([
                dict(data=step.data, schema=step.schema, baking=step.baking_schema, defaults=step.schema_defaults)
                for step in profile.steps]))
            source_major = analysis["source_version"].split(".")[0]
            schema_path = Path(tool.__file__).parent / f"spp_extractor/lib/v{source_major}_schema.json"
            source_schema = json.loads(schema_path.read_text("utf-8")) if schema_path.is_file() else {}
            attempted = 0
            for stream in inspected:
                attempted += 1
                if stream.status == "not_hbo":
                    continue
                streams.append(dict(dataset=stream.dataset, status=stream.status))
                diagnostics.extend(d.to_dict() for d in stream.diagnostics)
                if stream.status == "decoded":
                    try:
                        _source_semantics(stream, source_schema, profile)
                    except USPPError as exc:
                        diagnostics.append(exc.diagnostic.to_dict())
            if attempted != len(nodes):
                diagnostics.append(Diagnostic("ANALYSIS_INCOMPLETE", "Not every dataset could be inspected within the scan budget", category="policy").to_dict())
            renames = profile.dataset_renames
            outputs = [renames.get(path, path) for path in nodes if not path.startswith("texture-cache")]
            if len(outputs) != len(set(outputs)):
                diagnostics.append(Diagnostic("DATASET_RENAME_COLLISION", "Migration maps distinct datasets to one output", category="unsupported").to_dict())
            if any(renames.get(p, p).rpartition('/')[0] != p.rpartition('/')[0] for p in nodes):
                diagnostics.append(Diagnostic("DATASET_RENAME_STRUCTURE", "Migration moves datasets between groups without a verified hierarchy mapping", category="unsupported").to_dict())
            if any(p.startswith("texture-cache") for p in nodes):
                losses.append("Computed texture-cache datasets are omitted and require re-evaluation in Painter.")
            if any(p.endswith(".sbsar") for p in nodes) or int(target.split(".")[0]) <= 8 and any(
                    m.name.endswith(".sbsar.bin") and "alg_meta" not in m.name for m in archive.iter_members()):
                diagnostics.append(Diagnostic("SUBSTANCE_EVALUATION_REQUIRED", "Embedded Substance archives need bounded target-engine evaluation before this conversion", category="missing_resource").to_dict())
            live = {r["id"]: r for r in analysis.get("raster_requests") or []}
            recorded = []
            raster = plain(archive.read_json("raster/manifest.json")) if "raster/manifest.json" in archive._members else {}
            for item in raster.get("requests", []):
                declared = item.get("target")
                if declared is None or tool.parse_ver(target) <= tool.parse_ver(declared):
                    recorded.append(item)
            required = list(({r["id"]: r for r in recorded} | live).values())
            skipped = {r.get("request_id") for r in raster.get("skipped_requests", []) if r.get("reason") == "unused_texture_set"}
            required = [r for r in required if r["id"] not in skipped]
            for item in required:
                if item["id"] not in live:
                    diagnostics.append(Diagnostic("RASTER_ASSOCIATION_UNKNOWN", "Recorded fallback request is not verified against the current source graph", category="unsupported").to_dict())
                assets = [a for a in archive.iter_rasters() if a.request_id == item["id"]]
                if not assets:
                    diagnostics.append(Diagnostic("MISSING_RASTER", "Required fallback capture is missing", category="missing_resource").to_dict())
                elif item.get("kind") != "mask":
                    from lib.hbo_reserializer._raster_replace import _entry_channel_mask
                    expected = (item.get("capture") or {}).get("channel_mask")
                    if type(expected) is not int or not 0 < expected < 2**63:
                        diagnostics.append(Diagnostic("RASTER_COVERAGE_UNKNOWN", "Required channel coverage is not established by the source graph", category="unsupported").to_dict())
                    else:
                        covered = 0
                        for asset in assets:
                            mask = _entry_channel_mask(plain(asset.metadata), {})
                            if mask is not None:
                                covered |= mask
                        if expected & ~covered:
                            diagnostics.append(Diagnostic("MISSING_RASTER_CHANNEL", "Required fallback channels are missing or lack a verified channel association", category="missing_resource").to_dict())
                    if (item.get("capture") or {}).get("mask_selector") and not any(
                            a.metadata.get("kind") == "mask" or a.metadata.get("channel") == "mask" for a in assets):
                        diagnostics.append(Diagnostic("MISSING_RASTER_MASK", "Required overlay mask capture is missing", category="missing_resource").to_dict())
                for asset in assets:
                    try:
                        if (asset.metadata.get("mime") or "image/png").lower() != "image/png":
                            fail("RASTER_FORMAT_UNSUPPORTED", "Required capture MIME type is not PNG", category="unsupported", member=asset.archive_path)
                        with archive.open_member(asset.archive_path) as data:
                            header = data.read(33)
                        if len(header) != 33 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[8:16] != b"\x00\x00\x00\x0dIHDR":
                            fail("RASTER_FORMAT_UNSUPPORTED", "Required capture is not a supported PNG", category="unsupported", member=asset.archive_path)
                        width, height = struct.unpack(">II", header[16:24])
                        if not width or not height or width * height > policy["max_image_pixels"]:
                            fail("RASTER_PIXEL_LIMIT", "Required capture exceeds the image pixel limit", category="policy", member=asset.archive_path)
                    except USPPError as exc:
                        diagnostics.append(exc.diagnostic.to_dict())
            analysis["raster_requests"] = required
            if required:
                losses.append("Raster fallback replaces editable graph features with captured pixels in the declared request scope.")
        native_losses = list(dict.fromkeys(losses))
        losses = list(native_losses)
        if extras:
            losses.append(f"{len(extras)} archive extension member(s) have no native SPP representation; original archive must be retained.")
        analysis["stream_inspection"] = streams
        analysis["lossy"] = bool(losses) or analysis.get("lossy", False)
        analysis["validation"] = report.to_dict()
        analysis["coverage"] = "legacy_profile_and_structural_checks; visual_fidelity_not_evaluated"
        return dict(analysis=analysis, losses=losses, native_losses=native_losses, diagnostics=diagnostics)


def _chunks(dataset):
    if not dataset.shape:
        import numpy as np
        scalar = np.empty((), dtype=dataset.dtype)
        dataset.read_direct(scalar)
        yield scalar.tobytes()
        return
    step = max(1, 1024**2 // dataset.dtype.itemsize)
    for prefix in itertools.product(*(range(n) for n in dataset.shape[:-1])):
        for start in range(0, dataset.shape[-1], step):
            yield dataset[prefix + (slice(start, start + step),)].tobytes()


def _check_attrs(obj, values, hints, orders, *, changed=False):
    import numpy as np
    if set(obj.attrs) != set(values):
        fail("NATIVE_OUTPUT_ATTRIBUTES", "Native output attribute names differ from the preservation contract", category="backend")
    for name, expected in values.items():
        if obj.attrs.get_id(name).dtype != np.dtype(hints[name]):
            fail("NATIVE_OUTPUT_ATTRIBUTES", "Native output attribute dtype differs from its declared dtype", category="backend")
        if name in orders and obj.attrs.get_id(name).get_type().get_order() != orders[name]:
            fail("NATIVE_OUTPUT_ATTRIBUTES", "Native output attribute byte order differs", category="backend")
        if changed and name == "m3_x64_128":
            continue
        if not np.array_equal(np.asarray(obj.attrs[name]), np.asarray(expected, dtype=np.dtype(hints[name])), equal_nan=True):
            fail("NATIVE_OUTPUT_ATTRIBUTES", "Native output attribute values differ", category="backend")


def _validate_output(source, output, data, request):
    import h5py
    import numpy as np
    native = _native_inventory(output, request["policy"])
    with Archive.open(source, policy=ArchivePolicy(**request["archive_policy"])) as archive, h5py.File(output, "r") as hf:
        nodes, groups, group_info, metadata = _structure(archive)
        downgrade = data["analysis"]["direction"] == "downgrade"
        renames = {}
        if downgrade:
            from lib.migration_profile import ACTIVE
            renames = ACTIVE.dataset_renames
        expected = {}
        for path, node in nodes.items():
            if downgrade and path.startswith("texture-cache"):
                continue
            expected[renames.get(path, path)] = (path, node)
        if not set(expected).issubset(native):
            fail("NATIVE_OUTPUT_DATASETS", "Native output is missing a planned dataset", category="backend")
        extras = sorted(set(native) - set(expected))
        if extras and (not downgrade or not data["analysis"].get("raster_requests") or any(not p.startswith("resources/") for p in extras)):
            fail("NATIVE_OUTPUT_DATASETS", "Native output contains unplanned datasets", category="backend")
        _check_attrs(hf, metadata.get("root_attributes", {}), metadata.get("root_attributes_dtypes", {}), metadata.get("root_attributes_orders", {}))
        checked = 0
        for target, (path, node) in expected.items():
            dataset, info = hf[target], archive._dataset_map[path]
            original_hash, _ = archive._digest(info.data_file)
            digest = hashlib.sha256()
            for chunk in _chunks(dataset):
                digest.update(chunk)
            changed = digest.hexdigest() != original_hash
            if not downgrade and (changed or list(dataset.shape) != node["shape"] or dataset.dtype != np.dtype(node["dtype"])):
                fail("NATIVE_OUTPUT_PRESERVATION", "Rebuild changed original native dataset bytes, shape, or dtype", category="backend", dataset=path)
            if dataset.dtype != np.dtype(node["dtype"]):
                fail("NATIVE_OUTPUT_DTYPE", "Native output dtype changed unexpectedly", category="backend", dataset=path)
            order = info.metadata.get("creation_props", {}).get("dtype_order")
            if order is not None and dataset.id.get_type().get_order() != order:
                fail("NATIVE_OUTPUT_DTYPE", "Native output dataset byte order changed", category="backend", dataset=path)
            if changed:
                raw = dataset[()].tobytes()
                if raw[:4] == struct.pack("<I", 0x1B7C2FDD):
                    from uspp.codecs import decode_hbo
                    result = decode_hbo(raw, policy=DecodePolicy(**request["decode_policy"]))
                    if result.status != "decoded":
                        fail("NATIVE_OUTPUT_HBO", "Migrated output stream failed independent inspection", category="backend", dataset=path)
                elif not (path == "projectsettings.ini" or path.endswith((".shader", ".spexp"))):
                    fail("NATIVE_OUTPUT_UNPLANNED_CHANGE", "A dataset without a declared migration changed", category="backend", dataset=path)
                if "m3_x64_128" in info.metadata.get("attributes", {}):
                    from spp_builder import _m3_x64_128
                    if tuple(int(v) for v in dataset.attrs["m3_x64_128"]) != _m3_x64_128(raw):
                        fail("NATIVE_OUTPUT_CHECKSUM", "Migrated native checksum does not match its payload", category="backend", dataset=path)
            _check_attrs(dataset, plain(info.metadata.get("attributes", {})), plain(info.metadata.get("attributes_dtypes", {})),
                         plain(info.metadata.get("attributes_orders", {})), changed=changed)
            checked += 1
        for group in groups - {""}:
            if group not in hf or not isinstance(hf[group], h5py.Group):
                fail("NATIVE_OUTPUT_GROUPS", "Native output is missing a declared group", category="backend")
            info = group_info.get(group, {})
            _check_attrs(hf[group], info.get("attributes", {}), info.get("attributes_dtypes", {}), info.get("attributes_orders", {}))
        saved = None
        if "projectsettings.ini" in hf:
            from spp_extractor import _parse_project_settings, _painter_version
            saved = _painter_version(_parse_project_settings(hf["projectsettings.ini"][()].tobytes()))
            expected_label = data["analysis"].get("effective_saved_version") if downgrade else data["analysis"]["source_version"]
            expected = tuple(int(v) for v in (str(expected_label).split('.') + ['0'])[:2])
            if not saved or (saved['major'], saved['minor']) != expected:
                fail("NATIVE_OUTPUT_VERSION", "Native output saved revision differs from the planned format", category="backend")
        return dict(checked_datasets=checked, injected_datasets=extras, original_streams_preserved=not downgrade,
                    saved_revision=saved, requires_native_upgrade=data["analysis"]["direction"] == "native_upgrade",
                    creation_properties="not_fully_compared",
                    painter_validation="not_performed", visual_fidelity="not_evaluated")


def _pack_source(tool, request, output):
    import h5py
    inventory = _native_inventory(request["source"], request["policy"])
    code = tool.cmd_pack(argparse.Namespace(input=request["source"], output=str(output), verbose=True))
    if code:
        fail("BACKEND_FAILED", "Native packing failed", category="backend")
    with Archive.open(output, policy=ArchivePolicy(**request["archive_policy"])) as archive, h5py.File(request["source"], "r") as hf:
        if not archive.validate(verify_payloads=True).valid:
            fail("BACKEND_OUTPUT_INVALID", "Packed archive failed validation", category="backend")
        _structure(archive)
        if set(inventory) != {d.path for d in archive.iter_datasets()}:
            fail("BACKEND_OUTPUT_INVALID", "Packing omitted native datasets", category="backend")
        for dataset in archive.iter_datasets():
            original = hashlib.sha256()
            for chunk in _chunks(hf[dataset.path]):
                original.update(chunk)
            packed, _ = archive._digest(dataset.data_file)
            if packed != original.hexdigest():
                fail("BACKEND_OUTPUT_INVALID", "Packing changed original dataset bytes", category="backend", dataset=dataset.path)
    return inventory


def _main(request):
    _limits(request["policy"])
    tool = _load_engine(request["engine"])
    source = request["source"]
    if request["operation"] == "pack":
        inventory = _pack_source(tool, request, request["output"])
        return dict(tool_version=tool.TOOL_VERSION, packed_datasets=len(inventory))
    if request["operation"] in ("plan_native", "convert"):
        source = str(Path(request["result"]).with_name("intermediate.uspp"))
        _pack_source(tool, request, source)
    data = _analyze(tool, source, request["target"], request)
    if request["operation"] in ("build", "convert"):
        if _hash(_canonical(data)) != request["analysis_sha256"]:
            fail("STALE_PLAN", "Conversion analysis changed since approval", category="unsupported")
        if any(d["severity"] == "error" for d in data["diagnostics"]):
            fail("CONVERSION_BLOCKED", "Required resources or supported semantics are missing", category="unsupported")
        if data["losses"] and request.get("allow_lossy") is not True:
            fail("LOSS_APPROVAL_REQUIRED", "Planned losses require explicit approval", category="unsupported")
        if request["operation"] == "convert":
            code = tool.cmd_convert(argparse.Namespace(input=request["source"], target=request["target"], output=request["output"],
                keep_uspp=None, raster_capture_dir=None, raster_budget_mb=None, verbose=True))
        else:
            code = tool.cmd_build(argparse.Namespace(uspp=source, target=request["target"], output=request["output"], verbose=True))
        if code:
            fail("BACKEND_FAILED", "Native reconstruction failed", category="backend")
        data["output_validation"] = _validate_output(source, request["output"], data, request)
    return data


if __name__ == "__main__":
    # Parent establishes the process job/session before releasing this gate.
    if sys.stdin.buffer.read(1) != b"\n":
        raise SystemExit(125)
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    request = json.loads(Path(sys.argv[1]).read_text("utf-8"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from uspp import Archive, ArchivePolicy, DecodePolicy, Diagnostic, USPPError
    from uspp._documents import canonical as _canonical
    from uspp.diagnostics import fail
    from uspp.models import plain
    try:
        result = dict(ok=True, result=_main(request))
    except ImportError as exc:
        result = dict(ok=False, diagnostic=Diagnostic("BACKEND_DEPENDENCY", f"Optional backend dependency unavailable: {exc.name}", category="backend").to_dict())
    except USPPError as exc:
        result = dict(ok=False, diagnostic=exc.diagnostic.to_dict())
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        result = dict(ok=False, diagnostic=Diagnostic("BACKEND_FAILED", "The legacy backend failed; bounded logs contain details", category="backend").to_dict())
    payload = _canonical(result)
    if len(payload) > request["policy"]["max_result_bytes"]:
        result = dict(ok=False, diagnostic=Diagnostic("BACKEND_RESULT_LIMIT", "Worker result exceeded policy", category="policy").to_dict())
        payload = _canonical(result)
    Path(request["result"]).write_bytes(payload)
    raise SystemExit(0 if result["ok"] else 1)
