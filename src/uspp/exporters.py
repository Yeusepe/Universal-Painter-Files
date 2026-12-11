"""Working inspection and byte-copy exporters; no pixel evaluation is implied."""
from contextlib import contextmanager
import hashlib
import gzip
import json
import os
from pathlib import Path
import shutil
import tempfile
import unicodedata
from .diagnostics import Diagnostic, USPPError, fail
from .models import DecodePolicy, plain, _binary_view


def _output_path(archive, output):
    destination = Path(output).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = destination.parent.resolve() / destination.name
    if destination.exists() or destination.is_symlink():
        fail("OUTPUT_EXISTS", "Output already exists; select a new destination", category="output")
    if archive is not None:
        source_path = archive.path if hasattr(archive, "path") else Path(archive).resolve()
        if destination == source_path:
            fail("SOURCE_OVERWRITE", "Output cannot replace the source archive", category="output")
    return destination


@contextmanager
def staged_file_path(archive, output):
    """Yield (private path, read/write stream), then publish exclusively on success."""
    destination = _output_path(archive, output)
    fd, name = tempfile.mkstemp(prefix=".uspp-", dir=destination.parent)
    stage = Path(name)
    try:
        with os.fdopen(fd, "w+b") as stream:
            yield stage, stream
            stream.flush()
            os.fsync(stream.fileno())
        # Linking publishes a complete file and atomically refuses an existing name.
        os.link(stage, destination)
    except FileExistsError as exc:
        raise USPPError("OUTPUT_EXISTS", "Output already exists", category="output") from exc
    finally:
        stage.unlink(missing_ok=True)


@contextmanager
def staged_file(archive, output):
    with staged_file_path(archive, output) as (_, stream):
        yield stream


@contextmanager
def staged_directory(archive, output):
    """Create an exclusive output directory; remove our output on failure.

    Files become visible as they are written. Unlike file publication, this does
    not promise an atomic directory rename across platforms.
    """
    destination = _output_path(archive, output)
    try:
        destination.mkdir()
    except FileExistsError as exc:
        raise USPPError("OUTPUT_EXISTS", "Output already exists", category="output") from exc
    try:
        yield destination
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def inspection(archive, *, include_source_paths=False, decode=False, dataset_paths=None,
               decode_policy=None, embed_binary=False, max_embed_bytes=1024**2):
    if embed_binary and not decode:
        raise ValueError("embed_binary requires decode=True")
    if type(max_embed_bytes) is not int or max_embed_bytes < 0:
        raise ValueError("max_embed_bytes must be a nonnegative integer")
    result = {
        "schema_version": "1.0",
        "kind": "uspp-inspection",
        "manifest": plain(archive.manifest),
        "capabilities": list(archive.capabilities),
        "members": [item.to_dict() for item in archive.iter_members()],
        "validation": archive.validate().to_dict(),
        "binary_data": "references",
        "decoded_data": "not_requested",
        "reference_base": "source_archive_members",
        "coverage": {"preserved_bytes": "available_from_source_archive", "semantic_model": False,
                     "rendered_equivalence": "not_evaluated"},
    }
    result["status"] = result["validation"]["status"]
    result["diagnostics"] = list(result["validation"]["diagnostics"])
    if archive.container_supported:
        result["datasets"] = [ds.to_dict() for ds in archive.iter_datasets()]
        result["rasters"] = [asset.to_dict() for asset in archive.iter_rasters()] if "raster_extraction" in archive.capabilities else []
        result["documents"] = {}
        for name in ("metadata.json", "structure.json", "groups.json", "raster/manifest.json"):
            if name in archive._members:
                try:
                    result["documents"][name] = plain(archive.read_json(name))
                except USPPError:
                    # validate() already records the error; other documents remain useful.
                    result["documents"][name] = {"unavailable": True, "raw_member": name}
    if decode and archive.container_supported:
        paths = tuple(dataset_paths) if dataset_paths is not None else tuple(ds.path for ds in archive.iter_datasets())
        attempted, decoded, failures, embedded = set(), [], 0, 0
        policy = decode_policy if decode_policy is not None else DecodePolicy()
        for stream in archive.iter_decoded(dataset_paths=paths, policy=policy):
            attempted.add(stream.dataset)
            if stream.status != "not_hbo":
                view = stream.to_dict(embed_binary=embed_binary, max_embed_bytes=max_embed_bytes - embedded)
                embedded += view["embedded_bytes"]
                decoded.append(view)
                result["diagnostics"].extend(view["diagnostics"])
                failures += stream.status != "decoded"
        unattempted = [p for p in paths if p not in attempted]
        if unattempted:
            result["diagnostics"].append(Diagnostic("HBO_SCAN_INCOMPLETE", f"{len(unattempted)} datasets were not attempted after the scan limit",
                                                    severity="warning", category="policy").to_dict())
        result["decoded_data"] = "partial" if failures or unattempted else "complete"
        result["decoded_streams"] = decoded
        result["coverage"]["hbo"] = dict(requested_datasets=len(paths), attempted_datasets=len(attempted),
                                           decoded_streams=sum(v["status"] == "decoded" for v in decoded),
                                           opaque_streams=failures, unattempted_datasets=unattempted,
                                           embedded_bytes=embedded)
        if embed_binary:
            result["binary_data"] = "embedded_values"
        if result["decoded_data"] == "partial" and result["status"] == "valid":
            result["status"] = "partial"
    elif decode:
        result["decoded_data"] = "unsupported"
    if not include_source_paths and isinstance(result["manifest"].get("source_file"), str):
        result["manifest"]["source_file"] = "<redacted-path>"
    return result


def _write_json(stream, value, limit, *, compact=False):
    total = 0
    for part in json.JSONEncoder(sort_keys=True, ensure_ascii=True, allow_nan=False,
                                 indent=None if compact else 2).iterencode(value):
        data = part.encode("utf-8")
        total += len(data)
        if total + 1 > limit:
            fail("EXPORT_LIMIT", "JSON output exceeds policy", category="policy")
        stream.write(data)
    stream.write(b"\n")


def export_json(archive, output, *, include_source_paths=False, decode=True, dataset_paths=None,
                decode_policy=None, embed_binary=False, max_embed_bytes=1024**2):
    value = inspection(archive, include_source_paths=include_source_paths, decode=decode,
                       dataset_paths=dataset_paths, decode_policy=decode_policy,
                       embed_binary=embed_binary, max_embed_bytes=max_embed_bytes)
    with staged_file(archive, output) as stream:
        _write_json(stream, value, archive.policy.max_export_bytes)
    return dict(status=value["status"], diagnostics=value["diagnostics"], validation=value["validation"],
                decoded_data=value["decoded_data"], coverage=value["coverage"])


def export_data(archive, output, *, decode_policy=None, cancel=None, node_records=False, _native_source=None):
    """Export complete original bytes and portable, source-linked native value views.

    Each dataset gets its own decode budget. Unknown/limited interpretations do
    not prevent preserving the source or exporting other available datasets.
    """
    policy = decode_policy if decode_policy is not None else DecodePolicy()
    if not isinstance(policy, DecodePolicy):
        raise TypeError("decode_policy must be DecodePolicy")

    def check():
        if cancel is not None and cancel.is_set():
            fail("CANCELLED", "Project data export cancelled", category="cancelled")

    check()
    source = archive._fingerprint(check)
    with staged_directory(archive, output) as stage:
        native_info = None
        if _native_source is not None:
            native_path, expected_stat = _native_source
            native_digest, native_size = hashlib.sha256(), 0
            with native_path.open("rb") as original, (stage / "source.spp").open("xb") as target:
                while chunk := original.read(1024**2):
                    check()
                    target.write(chunk)
                    native_digest.update(chunk)
                    native_size += len(chunk)
                observed = os.fstat(original.fileno())
            after = native_path.stat()
            for current in (observed, after):
                if (not os.path.samestat(expected_stat, current) or
                    (current.st_size, current.st_mtime_ns) != (expected_stat.st_size, expected_stat.st_mtime_ns)):
                    fail("SOURCE_CHANGED", "Native source changed during project data export", category="unsupported")
            native_info = dict(path="source.spp", original_name=native_path.name,
                               sha256=native_digest.hexdigest(), size=native_size)
        digest, size = hashlib.sha256(), 0
        with archive.path.open("rb") as original, (stage / "source.uspp").open("xb") as target:
            while chunk := original.read(min(1024**2, archive.policy.max_read_bytes)):
                check()
                target.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        if dict(sha256=digest.hexdigest(), size=size) != source:
            fail("SOURCE_CHANGED", "Source changed while copying the complete archive", category="unsupported")
        document = inspection(archive, include_source_paths=True)
        views, failures = [], 0
        if archive.container_supported:
            for index, dataset in enumerate(archive.iter_datasets()):
                check()
                records_path = stage / f"decoded/dataset-{index:06d}.jsonl.gz"
                record_count = 0
                if node_records:
                    records_path.parent.mkdir(exist_ok=True)
                    with gzip.open(records_path, "xb", compresslevel=1) as records:
                        def visit(node):
                            nonlocal record_count
                            record_id = record_count + 1
                            view, _ = _binary_view(node, dataset=dataset.path, member=dataset.data_file,
                                digest=None, embed_binary=False, max_embed_bytes=0)
                            line = json.dumps(dict(id=record_id, node=view), ensure_ascii=True,
                                              allow_nan=False, separators=(",", ":")).encode() + b"\n"
                            if len(line) > archive.policy.max_export_bytes:
                                fail("EXPORT_LIMIT", "Native node record exceeds output policy", category="policy")
                            records.write(line)
                            record_count = record_id
                            return {"node_id": record_id}
                        stream = archive.visit_dataset(dataset.path, visit, policy=policy, cancel=cancel)
                    if not record_count:
                        records_path.unlink()
                else:
                    stream = archive.decode_dataset(dataset.path, policy=policy, cancel=cancel)
                item = dict(dataset=dataset.path, member=dataset.data_file, status=stream.status, path=None)
                if stream.status != "not_hbo":
                    relative = f"decoded/dataset-{index:06d}.json"
                    path = stage / relative
                    path.parent.mkdir(exist_ok=True)
                    try:
                        with path.open("xb") as target:
                            view = stream.to_dict()
                            if node_records:
                                view["kind"] = "uspp-native-node-stream"
                                view["records"] = records_path.name if record_count else None
                                view["record_count"] = record_count
                            _write_json(target, view, archive.policy.max_export_bytes)
                        item["path"] = relative
                    except USPPError as exc:
                        if exc.diagnostic.code != "EXPORT_LIMIT":
                            raise
                        path.unlink(missing_ok=True)
                        item["status"] = "limited"
                        document["diagnostics"].append(exc.diagnostic.to_dict())
                    document["diagnostics"].extend(d.to_dict() for d in stream.diagnostics)
                    failures += item["status"] != "decoded"
                views.append(item)
        document["data_export"] = dict(source_archive=dict(path="source.uspp", **source), datasets=views)
        if native_info is not None:
            document["data_export"]["native_source"] = native_info
        document["decoded_data"] = ("partial" if failures else "complete") if archive.container_supported else "unsupported"
        document["coverage"].update(preserved_bytes="included_complete_source_archive",
                                    primitive_values="confirmed_storage_views; unknowns_retain_raw_references")
        if failures or document["status"] != "valid":
            document["status"] = "partial"
        check()
        if archive._fingerprint(check) != source:
            fail("SOURCE_CHANGED", "Source changed before project data export finished", category="unsupported")
        with (stage / "project.json").open("xb") as target:
            _write_json(target, document, archive.policy.max_export_bytes)
        check()
    return dict(status=document["status"], output=str(Path(output).absolute()), source=source,
                datasets=len(views), decoded_datasets=sum(v["status"] == "decoded" for v in views),
                diagnostics=document["diagnostics"])


def _copy(archive, member, destination):
    digest = hashlib.sha256()
    size = 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    with archive.open_member(member) as source, destination.open("xb") as target:
        while chunk := source.read(min(1024**2, archive.policy.max_read_bytes)):
            target.write(chunk)
            size += len(chunk)
            digest.update(chunk)
    return digest.hexdigest(), size


def _extraction_key(name):
    """Validate a portable extraction path; archive reads do not use this rule."""
    if not name or "\\" in name or "\x00" in name or name.startswith("/"):
        fail("UNSAFE_PATH", "Unsafe extraction path", category="output", member=name)
    relative = name[:-1] if name.endswith("/") else name
    reserved = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    reserved.update(f"{prefix}{n}" for prefix in ("COM", "LPT") for n in "123456789¹²³")
    for part in relative.split("/"):
        if (part in ("", ".", "..") or part.endswith((" ", "."))
                or any(ord(c) < 32 or c in '<>:"|?*' for c in part)
                or part.split(".")[0].upper() in reserved):
            fail("UNSAFE_PATH", "Member cannot be extracted to a portable path", category="output", member=name)
    return unicodedata.normalize("NFC", relative).casefold()


def extract_members(archive, output, *, members=None):
    """Extract all raw members, including unknown entries, or an explicit selection.

    Raw extraction does not interpret JSON references or synthesize absent data.
    """
    selected = tuple(members) if members is not None else tuple(i.name for i in archive.iter_members())
    if len(set(selected)) != len(selected):
        fail("DUPLICATE_SELECTION", "Member selection contains duplicates")
    destinations = {}
    for name in selected:
        if name not in archive._members:
            fail("MEMBER_NOT_FOUND", "Selected member does not exist", member=name)
        key = _extraction_key(name)
        if key in destinations:
            fail("DUPLICATE_MEMBER", "Selected members collide at the extraction destination", category="output", member=name)
        destinations[key] = name
    for key, name in destinations.items():
        parts = key.split("/")
        for i in range(1, len(parts)):
            parent = destinations.get("/".join(parts[:i]))
            if parent and not parent.endswith("/"):
                fail("PATH_COLLISION", "An extraction path's parent is a file", category="output", member=name)
    count = 0
    with staged_directory(archive, output) as stage:
        for name in selected:
            if archive._members[name].is_dir():
                (stage / name).mkdir(parents=True, exist_ok=True)
            else:
                _copy(archive, name, stage / name)
                count += 1
    return dict(status="success", extracted_members=count)


def extract_rasters(archive, output, *, request_ids=None):
    archive._ensure_supported()
    selected = set(request_ids) if request_ids is not None else None
    raw = plain(archive._json("raster/manifest.json", optional=True)) or {}
    if raw and (type(raw.get("version")) is not int or raw.get("version") != 1):
        fail("RASTER_VERSION_UNSUPPORTED", "Cannot interpret this raster manifest", category="unsupported")
    requests = raw.get("requests", [])
    if selected is not None:
        known = {r["id"] for r in requests} | {a.request_id for a in archive.iter_rasters()}
        if selected - known:
            fail("REQUEST_NOT_FOUND", "Selected raster request does not exist")
        requests = [r for r in requests if r["id"] in selected]
    diagnostics = []
    assets = []
    have = set()
    copied = {}
    with staged_directory(archive, output) as stage:
        for asset in archive.iter_rasters():
            if selected is not None and asset.request_id not in selected:
                continue
            info = archive._members.get(asset.archive_path)
            if info is None or info.is_dir():
                diagnostics.append(Diagnostic("MISSING_RASTER", "Captured raster payload is absent", member=asset.archive_path))
                continue
            if asset.archive_path not in copied:
                name = hashlib.sha256(asset.archive_path.encode("utf-8")).hexdigest()
                extension = Path(asset.archive_path).suffix.lower()
                if not extension[1:].isalnum() or len(extension) > 12:
                    extension = ".bin"
                path = f"assets/{name}{extension}"
                sha, size = _copy(archive, asset.archive_path, stage / path)
                copied[asset.archive_path] = (path, sha, size)
            path, sha, size = copied[asset.archive_path]
            if asset.sha256 is not None and sha != asset.sha256:
                fail("HASH_MISMATCH", "Captured raster hash does not match", member=asset.archive_path)
            if asset.size is not None and size != asset.size:
                fail("RASTER_SIZE_MISMATCH", "Captured raster size does not match", member=asset.archive_path)
            item = asset.to_dict()
            item.update(output_path=path, actual_sha256=sha, actual_size=size,
                        declared_hash_verified=asset.sha256 is not None)
            assets.append(item)
            have.add(asset.request_id)
        skipped = set()
        for request in raw.get("skipped_requests", []):
            if not isinstance(request, dict):
                fail("JSON_SHAPE", "Skipped raster requests must be objects", member="raster/manifest.json")
            if request.get("reason") == "unused_texture_set" and isinstance(request.get("request_id"), str):
                skipped.add(request["request_id"])
        missing = [r for r in requests if r["id"] not in have and r["id"] not in skipped]
        for request in missing:
            diagnostics.append(Diagnostic("MISSING_CAPTURE", f"No captured pixels for request {request['id']}", category="missing_resource"))
        if not assets and not requests:
            diagnostics.append(Diagnostic("NO_CAPTURES", "Archive contains no selected captures", severity="warning", category="missing_optional"))
        known = {r["id"] for r in requests}
        for asset in assets:
            if asset.get("request_id") not in known:
                diagnostics.append(Diagnostic("RASTER_ASSOCIATION_UNKNOWN", "Capture has no matching request metadata", severity="warning", category="missing_optional", member=asset.get("archive_path")))
        status = "partial" if any(d.severity == "error" for d in diagnostics) else "success" if assets else "empty"
        index = dict(schema_version="1.0", kind="uspp-captured-rasters", status=status,
                     assets=assets, requests=requests, missing_requests=missing,
                     skipped_requests=raw.get("skipped_requests", []),
                     diagnostics=[d.to_dict() for d in diagnostics],
                     coverage="existing_captures_only", rendered_equivalence="not_evaluated")
        with (stage / "index.json").open("xb") as stream:
            _write_json(stream, index, archive.policy.max_export_bytes)
    return index
