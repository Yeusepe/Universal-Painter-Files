"""Private ABI-1 dispatch for the compiled embedding library; no subprocesses.

Handles are process-local monotonic IDs. Each archive serializes operations;
cancellation uses a separate Event so it never waits behind a stream read.
"""
from dataclasses import dataclass, field
import json
import threading
from . import Archive, ArchivePolicy, USPPError
from ._documents import loads
from .exporters import _write_json
from .models import plain
import io
import os
import tempfile

ABI_VERSION = 1
OK, INVALID_ARGUMENT, INVALID_HANDLE, INVALID_DATA, IO_ERROR, UNSUPPORTED, LIMIT, CANCELLED, INTERNAL = range(9)
MAX_HANDLES, MAX_STREAMS = 1024, 4096
_next = 1
_guard = threading.RLock()
_archives, _streams = {}, {}
_opening = 0
_opening_streams = 0


def _diagnostic(code="OK", message="", category="none"):
    return json.dumps(dict(schema_version="1.0", kind="uspp-native-error", code=code, message=message[:8192], category=category),
                      ensure_ascii=True, separators=(",", ":")).encode("ascii")


@dataclass
class _Archive:
    archive: Archive
    lock: object = field(default_factory=threading.RLock)
    cancel: object = field(default_factory=threading.Event)
    error: bytes = field(default_factory=_diagnostic)
    closed: bool = False
    project: object = None

    def check(self):
        if self.closed:
            raise USPPError("FFI_HANDLE_CLOSED", "Archive handle is closed", category="lifecycle")
        if self.cancel.is_set():
            raise USPPError("CANCELLED", "Archive operation cancelled", category="cancelled")
        self.archive._ensure_open()
        initial = self.archive._opened_stat
        current = os.fstat(self.archive._source.fileno())
        if (initial.st_size, initial.st_mtime_ns) != (current.st_size, current.st_mtime_ns):
            raise USPPError("SOURCE_CHANGED", "Source changed after its native handle was opened", category="unsupported")


def _id():
    global _next
    with _guard:
        value = _next
        _next += 1
    if value >= 2**63:
        raise USPPError("FFI_ID_LIMIT", "Native handle ID space exhausted", category="policy")
    return value


def _handle(identity):
    with _guard:
        result = _archives.get(identity)
    if result is None:
        raise USPPError("FFI_INVALID_HANDLE", "Archive handle is invalid or closed", category="lifecycle")
    return result


def _json(value, limit):
    stream = io.BytesIO()
    _write_json(stream, value, limit, compact=True)
    return stream.getvalue()


def dispatch(operation, identity=0, argument=None, extra=None):
    """Return (fixed status, scalar/bytes result, diagnostic bytes); never raise."""
    global _opening, _opening_streams
    owner = None
    try:
        if operation in ("open", "project_open", "project_open_spp"):
            policy = ArchivePolicy()
            backend = None
            if argument is not None:
                if len(argument) > 65536:
                    raise ValueError("native open policy exceeds 64 KiB")
                config = loads(argument, max_depth=8)
                if not isinstance(config, dict):
                    raise ValueError("native open policy must be a JSON object of ArchivePolicy overrides")
                if operation == "project_open_spp":
                    from .backends import LegacyBackend, BackendPolicy
                    policy = ArchivePolicy(**config.pop("archive_policy", {}))
                    backend_policy = BackendPolicy(**config.pop("backend_policy", {}))
                    backend = LegacyBackend(**config, archive_policy=policy,
                        policy=backend_policy)
                else:
                    policy = ArchivePolicy(**config)
            if operation == "project_open_spp" and backend is None:
                raise ValueError("SPP opening requires configured engine options")
            if policy.max_read_bytes > 64 * 1024**2 or policy.max_export_bytes > 64 * 1024**2:
                raise ValueError("ABI 1 caps individual read/export buffers at 64 MiB")
            path = extra.decode("utf-8")
            with _guard:
                if len(_archives) + _opening >= MAX_HANDLES:
                    raise USPPError("FFI_HANDLE_LIMIT", "Native archive handle limit exceeded", category="policy")
                _opening += 1
            archive, project = None, None
            try:
                if operation in ("project_open", "project_open_spp"):
                    from .project import Project
                    project = Project.open(path, policy=policy, backend=backend)
                    archive = project.archive
                else:
                    archive = Archive.open(path, policy=policy)
                state = _Archive(archive, project=project)
                if project is not None:
                    project._cancel = state.cancel
                with _guard:
                    identity = _id()
                    _archives[identity] = state
            except BaseException:
                if project is not None:
                    project.close()
                elif archive is not None:
                    archive.close()
                raise
            finally:
                with _guard:
                    _opening -= 1
            return OK, identity, b""
        owner = _handle(identity)
        if operation == "cancel":
            if owner.closed:
                raise USPPError("FFI_HANDLE_CLOSED", "Archive handle is closed", category="lifecycle")
            owner.cancel.set()
            return OK, 0, b""
        if operation == "reset_cancel":
            with owner.lock:
                if owner.closed:
                    raise USPPError("FFI_HANDLE_CLOSED", "Archive handle is closed", category="lifecycle")
                owner.cancel.clear()
            return OK, 0, b""
        if operation == "error":
            return OK, owner.error, b""
        with owner.lock:
            if operation == "close":
                if owner.closed:
                    raise USPPError("FFI_HANDLE_CLOSED", "Archive handle is closed", category="lifecycle")
                owner.closed = True
                with _guard:
                    _archives.pop(identity, None)
                    for key in [key for key, (archive_id, _) in _streams.items() if archive_id == identity]:
                        _streams.pop(key)[1].close()
                owner.project.close() if owner.project is not None else owner.archive.close()
                return OK, 0, b""
            if operation == "stream_close":
                with _guard:
                    entry = _streams.get(argument)
                if entry is None or entry[0] != identity:
                    raise USPPError("FFI_INVALID_STREAM", "Stream is invalid or belongs to another archive", category="lifecycle")
                entry[1].close()
                with _guard:
                    _streams.pop(argument, None)
                return OK, 0, b""
            owner.check()
            archive = owner.archive
            if operation == 'image_info':
                from . import _project_bridge as bridge
                with _guard:
                    entry = _streams.get(argument)
                if owner.project is None or entry is None or entry[0] != identity or not hasattr(entry[1], 'image_info'):
                    raise ValueError('Select an open image stream from this project')
                return OK, bridge.encode(entry[1].image_info, archive.policy.max_export_bytes, owner.check), b''
            if operation.startswith("project_"):
                import cbor2
                from . import _project_bridge as bridge
                project = owner.project
                if project is None:
                    raise ValueError("Open a project handle for project operations")
                if operation == "project_save":
                    project.save(argument.decode("utf-8"))
                    return OK, 0, b""
                if len(argument) > archive.policy.max_read_bytes:
                    raise ValueError("Project request exceeds input byte policy")
                try:
                    request = cbor2.loads(argument, max_depth=archive.policy.max_json_depth, allow_duplicate_keys=False)
                except cbor2.CBORDecodeError as error:
                    raise ValueError("Invalid CBOR project request") from error
                if not isinstance(request, dict):
                    raise ValueError("Project request must be a CBOR map")
                if operation == 'project_image_open':
                    operation, argument = 'image_open', request
                else:
                    result = bridge.request(project, operation, request)
                    if operation in ('project_set', 'project_asset_export'):
                        return OK, 0, b""
                    return OK, bridge.encode(result, archive.policy.max_export_bytes, owner.check), b""
            if operation == "manifest":
                return OK, _json(plain(archive.manifest), archive.policy.max_export_bytes), b""
            if operation == "datasets":
                return OK, _json(dict(schema_version="1.0", kind="uspp-native-datasets", datasets=[dict(index=i, **dataset.to_dict()) for i, dataset in enumerate(archive.iter_datasets())]), archive.policy.max_export_bytes), b""
            if operation == "members":
                return OK, _json(dict(schema_version="1.0", kind="uspp-native-members", members=[dict(index=i, **member.to_dict()) for i, member in enumerate(archive.iter_members())]), archive.policy.max_export_bytes), b""
            if operation == "validate":
                if argument & ~3:
                    raise ValueError("validation flags may only contain payload CRC and raster hash bits")
                result = archive.validate(verify_payloads=bool(argument & 1), verify_hashes=bool(argument & 2), _check=owner.check)
                owner.check()
                return OK, _json(dict(schema_version="1.0", kind="uspp-native-validation", validation=result.to_dict()), archive.policy.max_export_bytes), b""
            if operation in ("dataset_open", "member_open", "image_open"):
                if operation == "dataset_open":
                    archive._ensure_supported()
                    entries = archive._datasets
                elif operation == 'member_open':
                    entries = archive._zip.infolist()
                if operation != 'image_open' and (type(argument) is not int or not 0 <= argument < len(entries)):
                    raise ValueError("entry index is outside the inventory")
                with _guard:
                    if len(_streams) + _opening_streams >= MAX_STREAMS:
                        raise USPPError("FFI_STREAM_LIMIT", "Native stream handle limit exceeded", category="policy")
                    _opening_streams += 1
                stream = None
                try:
                    if operation == 'image_open':
                        from .models import ExportPolicy
                        image = owner.project.asset(argument['id']).image(policy=ExportPolicy(**argument.get('policy', {})))
                        # File-backed samples reuse stream ownership without pinning image bytes in memory.
                        stream = tempfile.TemporaryFile()
                        stream.image_info = image.to_dict()
                        if image.icc_profile:
                            profile = stream.image_info['icc_profile']
                            profile.pop('data',None)
                            profile.pop('encoding',None)
                            profile['bytes'] = image.icc_profile
                        stream.write(image.pixels)
                        stream.seek(0)
                    else:
                        stream = archive.open_dataset(entries[argument].path) if operation == "dataset_open" else archive.open_member(entries[argument].filename)
                    owner.check()
                    with _guard:
                        key = _id()
                        _streams[key] = (identity, stream)
                except BaseException:
                    if stream is not None:
                        stream.close()
                    raise
                finally:
                    with _guard:
                        _opening_streams -= 1
                return OK, key, b""
            if operation == "read":
                with _guard:
                    entry = _streams.get(argument)
                if entry is None or entry[0] != identity:
                    raise USPPError("FFI_INVALID_STREAM", "Stream does not belong to this archive or is closed", category="lifecycle")
                stream = entry[1]
                if not 0 < extra <= archive.policy.max_read_bytes:
                    raise ValueError("read size must be positive and within ArchivePolicy.max_read_bytes")
                try:
                    data = stream.read(extra)
                    owner.check()
                except BaseException:
                    stream.close()
                    with _guard:
                        _streams.pop(argument, None)
                    raise
                return OK, data, b""
            raise ValueError("unknown native operation")
    except BaseException as exc:
        if isinstance(exc, USPPError):
            diagnostic = exc.diagnostic
            status = {"policy": LIMIT, "cancelled": CANCELLED, "unsupported": UNSUPPORTED,
                      "missing_resource": UNSUPPORTED, "lifecycle": INVALID_HANDLE}.get(diagnostic.category, INVALID_DATA)
            error = _diagnostic(diagnostic.code, str(exc), diagnostic.category)
        elif isinstance(exc, OSError):
            status, error = IO_ERROR, _diagnostic("IO_ERROR", exc.strerror or "Filesystem operation failed", "io")
        elif isinstance(exc, (ValueError, TypeError, KeyError, IndexError, UnicodeError, OverflowError)):
            status, error = INVALID_ARGUMENT, _diagnostic("FFI_ARGUMENT", str(exc), "invalid_argument")
        elif isinstance(exc, MemoryError):
            status, error = LIMIT, _diagnostic("FFI_MEMORY", "Native operation allocation failed", "policy")
        else:
            status, error = INTERNAL, _diagnostic("FFI_INTERNAL", "Unexpected SDK failure at native boundary", "internal")
        if owner is not None:
            owner.error = error
        return status, None, error
