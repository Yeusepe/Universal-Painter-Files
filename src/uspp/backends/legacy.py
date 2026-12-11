"""Content-bound plans over a caller-supplied source installation of uspp_tool."""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from ..archive import Archive
from .._documents import canonical as _canonical, loads, validate_document
from ..diagnostics import Diagnostic, USPPError, fail
from ..exporters import _write_json, staged_file
from ..models import ArchivePolicy, DecodePolicy, freeze, plain
from ._process import BackendPolicy, _disk_usage, run_worker


def _digest(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _read_json(path, limit):
    with Path(path).open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        fail("BACKEND_RESULT_LIMIT", "JSON protocol document exceeds its byte limit", category="policy")
    try:
        return loads(data)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise USPPError("BACKEND_PROTOCOL", "Malformed backend protocol JSON", category="backend") from exc


class BackendError(USPPError):
    def __init__(self, diagnostic, stdout="", stderr=""):
        super().__init__(diagnostic["code"], diagnostic["message"], category=diagnostic["category"],
                         member=diagnostic.get("member"), dataset=diagnostic.get("dataset"), offset=diagnostic.get("offset"))
        self.stdout, self.stderr = stdout, stderr


@dataclass(frozen=True)
class ConversionPlan:
    payload: object

    def __post_init__(self):
        try:
            body = plain(self.payload)
            validate_document(body, "conversion-plan.schema.json", "PLAN_INVALID")
            plan_id = body.pop("plan_id")
            if _digest(body) != plan_id:
                raise ValueError("Plan binding mismatch")
            for key, policy_type in (("backend", BackendPolicy), ("archive", ArchivePolicy), ("decode", DecodePolicy)):
                policy_type(**body["policies"][key])
            if body["evaluation_sha256"] != _digest(body["evaluation"]):
                raise ValueError("Evaluation binding mismatch")
            evaluation = body["evaluation"]
            if not set(evaluation["native_losses"]).issubset(evaluation["losses"]):
                raise ValueError("Invalid native loss report")
            if evaluation["analysis"]["target_version"] != body["target_painter"]:
                raise ValueError("Target and backend analysis disagree")
            body["plan_id"] = plan_id
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise USPPError("PLAN_INVALID", "Conversion plan is malformed or its content binding changed") from exc
        object.__setattr__(self, "payload", freeze(body))

    @classmethod
    def create(cls, body):
        body = plain(body)
        body["plan_id"] = _digest(body)
        return cls(body)

    @classmethod
    def from_dict(cls, value):
        return cls(value)

    @classmethod
    def load(cls, path):
        return cls.from_dict(_read_json(path, 16 * 1024**2))

    def to_dict(self):
        return plain(self.payload)

    def save(self, path):
        with staged_file(None, path) as stream:
            _write_json(stream, self.to_dict(), 16 * 1024**2)

    @property
    def plan_id(self):
        return self.payload["plan_id"]

    @property
    def losses(self):
        return self.payload["evaluation"]["losses"]

    @property
    def native_losses(self):
        return self.payload["evaluation"]["native_losses"]

    @property
    def diagnostics(self):
        return self.payload["evaluation"]["diagnostics"]

    @property
    def blocked(self):
        return not self.payload["evaluation"]["analysis"]["supported"] or any(d["severity"] == "error" for d in self.diagnostics)

    @property
    def status(self):
        return "blocked" if self.blocked else "ready"


@dataclass(frozen=True)
class ConversionResult:
    output: str
    sha256: str
    size: int
    plan_id: str | None
    details: object
    stdout: str = ""
    stderr: str = ""

    def to_dict(self):
        return dict(status="success", output=self.output, sha256=self.sha256, size=self.size,
                    plan_id=self.plan_id, details=plain(self.details), stdout=self.stdout, stderr=self.stderr)


class LegacyBackend:
    def __init__(self, engine, *, python_executable=None, policy=None,
                 archive_policy=None, decode_policy=None):
        self.engine = Path(engine).resolve()
        self.python = Path(python_executable or sys.executable).absolute()
        self.policy = policy if policy is not None else BackendPolicy()
        self.archive_policy = archive_policy if archive_policy is not None else ArchivePolicy()
        self.decode_policy = decode_policy if decode_policy is not None else DecodePolicy()
        if not isinstance(self.policy, BackendPolicy) or not isinstance(self.archive_policy, ArchivePolicy) or not isinstance(self.decode_policy, DecodePolicy):
            raise TypeError("Backend, archive, and decode policies must use their typed policy classes")

    def _check(self, deadline, cancel):
        if cancel is not None and cancel.is_set():
            fail("BACKEND_CANCELLED", "Backend operation cancelled", category="cancelled")
        if time.monotonic() >= deadline:
            fail("BACKEND_TIMEOUT", "Backend operation deadline exceeded", category="backend")

    def _file(self, path, *, deadline, cancel, limit=None):
        if limit is not None and path.stat().st_size > limit:
            fail("BACKEND_INPUT_LIMIT", "Declared input size exceeds the operation budget", category="policy")
        digest, size = hashlib.sha256(), 0
        with path.open("rb") as source:
            while chunk := source.read(1024**2):
                self._check(deadline, cancel)
                size += len(chunk)
                if limit is not None and size > limit:
                    fail("BACKEND_INPUT_LIMIT", "Input exceeds policy", category="policy")
                digest.update(chunk)
        return digest.hexdigest(), size

    @contextmanager
    def _session(self, source, *, cancel):
        deadline = time.monotonic() + self.policy.max_milliseconds / 1000
        self._check(deadline, cancel)
        source = Path(source).resolve()
        if not source.is_file():
            fail("SOURCE_NOT_FOUND", "Source project does not exist")
        with tempfile.TemporaryDirectory(prefix="uspp-backend-") as directory:
            scratch = Path(directory)
            if not self.engine.is_file() or self.engine.suffix.lower() != ".py" or not self.python.is_file():
                fail("BACKEND_UNAVAILABLE", "Configure uspp_tool.py and an existing Python interpreter", category="backend")
            digest, size = self._file(source, deadline=deadline, cancel=cancel,
                                      limit=self.archive_policy.max_archive_bytes)
            yield scratch, source, dict(sha256=digest, size=size), deadline

    def _request(self, scratch, source, operation, target, deadline, cancel, **extras):
        for name in ("home", "temp", "cache"):
            (scratch / name).mkdir(exist_ok=True)
        request = dict(operation=operation, source=str(source), engine=str(self.engine),
                       result=str(scratch / "result.json"), output=str(scratch / ("output.uspp" if operation == "pack" else "output.spp")),
                       target=target,
                       policy=asdict(self.policy), archive_policy=asdict(self.archive_policy), decode_policy=asdict(self.decode_policy))
        request.update(extras)
        protocol = scratch / "request.json"
        protocol.write_bytes(_canonical(request))
        environment = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "LANG", "LC_ALL") if name in os.environ}
        environment.update(HOME=str(scratch / "home"), USERPROFILE=str(scratch / "home"),
            APPDATA=str(scratch / "cache"), LOCALAPPDATA=str(scratch / "cache"), XDG_CACHE_HOME=str(scratch / "cache"),
            TMP=str(scratch / "temp"), TEMP=str(scratch / "temp"), TMPDIR=str(scratch / "temp"),
            PATH=str(self.python.parent) + os.pathsep + os.defpath,
            USPP_SDK_SOURCE_NAME=request.get("source_name", "source.spp"), HDF5_PLUGIN_PRELOAD="::",
            OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
        remaining = max(1, int((deadline - time.monotonic()) * 1000))
        _disk_usage(scratch, self.policy.max_temp_bytes)
        try:
            process = run_worker([str(self.python), "-I", "-B", str(Path(__file__).with_name("_worker.py")), str(protocol)],
                                  cwd=scratch, env=environment, policy=replace(self.policy, max_milliseconds=remaining), cancel=cancel)
        except OSError as exc:
            raise USPPError("BACKEND_UNAVAILABLE", "Cannot launch the configured backend interpreter", category="backend") from exc
        result_path = Path(request["result"])
        stdout = process.stdout.decode("utf-8", "replace").replace(str(scratch), "<private>")
        stderr = process.stderr.decode("utf-8", "replace").replace(str(scratch), "<private>")
        if not result_path.is_file():
            raise BackendError(Diagnostic("BACKEND_CRASH", "Backend exited without a result (crash, memory limit, or missing runtime)", category="backend").to_dict(), stdout, stderr)
        result = _read_json(result_path, self.policy.max_result_bytes)
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            fail("BACKEND_PROTOCOL", "Backend response does not match the worker protocol", category="backend")
        if not result["ok"]:
            d = result["diagnostic"]
            raise BackendError(d, stdout, stderr)
        if process.returncode:
            fail("BACKEND_FAILED", "Backend reported success but exited unsuccessfully", category="backend")
        return result["result"], Path(request["output"]), stdout, stderr

    def _policies(self):
        return dict(backend=asdict(self.policy), archive=asdict(self.archive_policy), decode=asdict(self.decode_policy))

    @staticmethod
    def _target(target):
        if not re.fullmatch(r"[1-9][0-9]{0,4}(?:\.[0-9]{1,5})?", str(target)):
            fail("TARGET_VERSION", "Target must be a major or major.minor Painter version")
        values = [int(v) for v in str(target).split(".")]
        return str(values[0]) + (f".{values[1]}" if len(values) > 1 and values[1] else "")

    def _plan(self, source, target, source_format, cancel):
        target = self._target(target)
        with self._session(source, cancel=cancel) as (scratch, input_path, source_info, deadline):
            evaluation, _, _, _ = self._request(scratch, input_path, "plan_native" if source_format == "spp" else "plan", target, deadline, cancel,
                                               source_name=Path(source).name)
            if self._file(Path(source).resolve(), deadline=deadline, cancel=cancel)[0] != source_info["sha256"]:
                fail("STALE_PLAN", "Source changed during planning", category="unsupported")
            plan = ConversionPlan.create(dict(schema_version="1.0", kind="uspp-conversion-plan",
                source=dict(source_info, format=source_format), target_painter=target,
                policies=self._policies(), evaluation=evaluation, evaluation_sha256=_digest(evaluation)))
        return plan

    def plan(self, source, target, *, cancel=None):
        return self._plan(source, target, "uspp", cancel)

    def plan_native(self, source, target, *, cancel=None):
        return self._plan(source, target, "spp", cancel)

    def _execute(self, source, plan, output, source_format, allow_lossy, cancel):
        if not isinstance(plan, ConversionPlan):
            raise TypeError("plan must be a ConversionPlan")
        body = plan.payload
        if plan.blocked:
            fail("CONVERSION_BLOCKED", "The plan has unresolved blockers; loss approval cannot bypass them", category="unsupported")
        if plan.losses and allow_lossy is not True:
            fail("LOSS_APPROVAL_REQUIRED", "Explicit approval of the supplied plan's losses is required", category="unsupported")
        if body["source"]["format"] != source_format or plain(body["policies"]) != self._policies():
            fail("STALE_PLAN", "Plan source format or operation policies do not match", category="unsupported")
        if Path(output).exists() or Path(output).is_symlink():
            fail("OUTPUT_EXISTS", "Output already exists; select a new destination", category="output")
        with self._session(source, cancel=cancel) as (scratch, input_path, source_info, deadline):
            if source_info != {k: body["source"][k] for k in ("sha256", "size")}:
                fail("STALE_PLAN", "Plan source changed", category="unsupported")
            evaluation, generated, stdout, stderr = self._request(scratch, input_path, "convert" if source_format == "spp" else "build",
                body["target_painter"], deadline, cancel, analysis_sha256=body["evaluation_sha256"], allow_lossy=allow_lossy is True,
                source_name=Path(source).name)
            # Recheck bindings before publishing, not only after the context exits.
            if self._file(Path(source).resolve(), deadline=deadline, cancel=cancel)[0] != body["source"]["sha256"]:
                fail("STALE_PLAN", "An approved input changed before output commit", category="unsupported")
            digest, size = self._file(generated, deadline=deadline, cancel=cancel, limit=self.policy.max_temp_bytes)
            with staged_file(Path(source).resolve(), output) as destination, generated.open("rb") as stream:
                while chunk := stream.read(1024**2):
                    self._check(deadline, cancel)
                    destination.write(chunk)
                self._check(deadline, cancel)
            result = ConversionResult(str(Path(output).absolute()), digest, size, plan.plan_id,
                                      freeze(evaluation["output_validation"]), stdout, stderr)
        return result

    def build(self, source, plan, output, *, allow_lossy=False, cancel=None):
        return self._execute(source, plan, output, "uspp", allow_lossy, cancel)

    def convert(self, source, plan, output, *, allow_lossy=False, cancel=None):
        return self._execute(source, plan, output, "spp", allow_lossy, cancel)

    def pack(self, source, output, *, cancel=None):
        if Path(output).exists() or Path(output).is_symlink():
            fail("OUTPUT_EXISTS", "Output already exists; select a new destination", category="output")
        with self._session(source, cancel=cancel) as (scratch, input_path, source_info, deadline):
            details, generated, stdout, stderr = self._request(scratch, input_path, "pack", None, deadline, cancel, source_name=Path(source).name)
            if self._file(Path(source).resolve(), deadline=deadline, cancel=cancel)[0] != source_info["sha256"]:
                fail("STALE_PLAN", "Input changed before packing commit", category="unsupported")
            digest, size = self._file(generated, deadline=deadline, cancel=cancel, limit=self.policy.max_temp_bytes)
            with staged_file(Path(source).resolve(), output) as destination, generated.open("rb") as stream:
                while chunk := stream.read(1024**2):
                    self._check(deadline, cancel)
                    destination.write(chunk)
                self._check(deadline, cancel)
            result = ConversionResult(str(Path(output).absolute()), digest, size, None, freeze(details), stdout, stderr)
        return result

    def export_data(self, source, output, *, cancel=None, node_records=False):
        """Export native SPP information through the existing read-only pack path."""
        from ..exporters import export_data
        source = Path(source).resolve()
        source_stat = source.stat()
        with tempfile.TemporaryDirectory(prefix="uspp-data-") as directory:
            packed = Path(directory) / "source.uspp"
            self.pack(source, packed, cancel=cancel)
            with Archive.open(packed, policy=self.archive_policy) as archive:
                return export_data(archive, output, decode_policy=self.decode_policy, cancel=cancel,
                                   node_records=node_records, _native_source=(source, source_stat))
