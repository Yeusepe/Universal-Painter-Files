"""Opt-in read-only capability probing of a caller-configured Painter session."""
import base64
from dataclasses import dataclass, fields
import http.client
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
from ._documents import loads
from .diagnostics import USPPError, fail
from .models import freeze, plain
from .resources import FileResourceResolver, ResourcePolicy


@dataclass(frozen=True)
class PainterRemotePolicy:
    max_milliseconds: int = 10_000
    max_response_bytes: int = 1024**2
    max_reply_bytes: int = 64 * 1024
    max_script_bytes: int = 64 * 1024

    def __post_init__(self):
        for field in fields(self):
            if type(getattr(self, field.name)) is not int or getattr(self, field.name) <= 0:
                raise ValueError(f"{field.name} must be a positive integer")


def _probe_script(request_id, reply_path):
    # Only SDK-owned code executes; caller paths/nonces are encoded as data literals.
    config = json.dumps(dict(request_id=request_id, reply_path=str(reply_path)), ensure_ascii=True)
    body = """import json, os, sys
_uspp_config = json.loads(%r)
try:
    import substance_painter
    import substance_painter.project as _project
    import substance_painter.export as _export
    import substance_painter.js as _js
    _opened = bool(_project.is_open())
    _uspp_reply = dict(schema_version="1.0", kind="uspp-painter-capabilities",
        request_id=_uspp_config["request_id"], pid=os.getpid(), executable=os.path.abspath(sys.executable),
        application_version=str(_js.evaluate("alg.version.painter")), python_api_version=str(substance_painter.__version__),
        project_open=_opened, project_path=_project.file_path() if _opened else None,
        project_busy=bool(_project.is_busy()), project_unsaved=bool(_project.needs_saving()) if _opened else False,
        api=dict(texture_export=callable(getattr(_export,"export_project_textures",None)),
                 texture_inventory=callable(getattr(_export,"list_project_textures",None)),
                 javascript=callable(getattr(_js,"evaluate",None))))
except Exception as _error:
    _uspp_reply = dict(request_id=_uspp_config["request_id"], error=type(_error).__name__ + ": " + str(_error)[:512])
with open(_uspp_config["reply_path"], "x", encoding="utf-8") as _reply_file:
    json.dump(_uspp_reply, _reply_file, ensure_ascii=True, allow_nan=False)
""" % config
    # Painter may reuse its Python globals across requests. Keep probe names private.
    return "exec(%r, {})\n" % body


@dataclass(frozen=True)
class PainterCapabilities:
    payload: dict

    def __post_init__(self):
        object.__setattr__(self, "payload", freeze(plain(self.payload)))

    def to_dict(self):
        return plain(self.payload)


class PainterRemote:
    """Loopback-only probe; does not launch apps, open/save projects, or export pixels."""
    def __init__(self, executable, *, port=60041, expected_pid=None, policy=None):
        self.executable = Path(executable).absolute()
        self._caller_executable_names = {
            os.path.normcase(os.path.normpath(str(path))) for path in (self.executable, self.executable.resolve())}
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError("Painter remote port must be 1..65535")
        if expected_pid is not None and (type(expected_pid) is not int or not 1 <= expected_pid < 2**32):
            raise ValueError("expected_pid must be a positive process identifier")
        self.port, self.expected_pid = port, expected_pid
        self.policy = policy if policy is not None else PainterRemotePolicy()
        if not isinstance(self.policy, PainterRemotePolicy):
            raise TypeError("policy must be PainterRemotePolicy")

    def _post(self, script, deadline, *, cancel=None):
        data = script.encode("utf-8")
        if len(data) > self.policy.max_script_bytes:
            fail("PAINTER_SCRIPT_LIMIT", "SDK probe script exceeds policy", category="policy")
        body = json.dumps(dict(python=base64.b64encode(data).decode("ascii"))).encode("ascii")
        def check():
            if cancel is not None and cancel.is_set():
                fail("CANCELLED", "Painter probe cancelled", category="cancelled")
            if time.monotonic() >= deadline:
                fail("PAINTER_TIMEOUT", "Painter remote deadline exceeded", category="backend")
        check()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as transport:
            transport.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            transport.settimeout(max(0.001, deadline - time.monotonic()))
            connection = http.client.HTTPConnection("127.0.0.1", self.port)
            # Retain the socket even when HTTPConnection transfers it to a response.
            connection.sock = transport
            finished = threading.Event()
            def interrupt_wait():
                while not finished.wait(min(0.02, max(0, deadline - time.monotonic()))):
                    if cancel is not None and cancel.is_set() or time.monotonic() >= deadline:
                        try:
                            transport.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        # SocketIO defers ordinary close until its blocked reader exits.
                        try:
                            socket.close(transport.detach())
                        except OSError:
                            pass
                        return
            watchdog = threading.Thread(target=interrupt_wait, name="uspp-painter-http")
            watchdog.start()
            try:
                transport.connect(("127.0.0.1", self.port))
                connection.request("POST", "/run.json", body=body, headers={"Content-Type": "application/json", "Accept": "application/json"})
                with connection.getresponse() as response:
                    check()
                    if response.status != 200:
                        fail("PAINTER_HTTP", f"Painter remote returned HTTP {response.status}", category="backend")
                    result = response.read(self.policy.max_response_bytes + 1)
                check()
                if len(result) > self.policy.max_response_bytes:
                    fail("PAINTER_RESPONSE_LIMIT", "Painter remote response exceeds policy", category="policy")
                return result
            except (socket.timeout, TimeoutError) as exc:
                check()
                raise USPPError("PAINTER_TIMEOUT", "Painter remote probe timed out", category="backend") from exc
            except (OSError, http.client.HTTPException) as exc:
                check()
                raise USPPError("PAINTER_UNAVAILABLE", "Configured loopback Painter session is unavailable", category="missing_resource") from exc
            finally:
                finished.set()
                watchdog.join()
                connection.close()

    def probe(self, *, cancel=None):
        deadline = time.monotonic() + self.policy.max_milliseconds / 1000
        def check():
            if cancel is not None and cancel.is_set():
                fail("CANCELLED", "Painter probe cancelled", category="cancelled")
            if time.monotonic() >= deadline:
                fail("PAINTER_TIMEOUT", "Painter probe deadline exceeded", category="backend")
        check()
        configured = dict(path=str(self.executable))
        with tempfile.TemporaryDirectory(prefix="uspp-painter-probe-") as directory:
            reply_path = Path(directory) / "reply.json"
            request_id = secrets.token_hex(16)
            self._post(_probe_script(request_id, reply_path), deadline, cancel=cancel)
            check()
            if not reply_path.is_file() or reply_path.is_symlink():
                fail("PAINTER_REPLY_MISSING", "Painter did not write the SDK probe reply", category="backend")
            with reply_path.open("rb") as source:
                raw = source.read(self.policy.max_reply_bytes + 1)
            if len(raw) > self.policy.max_reply_bytes:
                fail("PAINTER_REPLY_LIMIT", "Painter capability reply exceeds policy", category="policy")
            try:
                value = loads(raw, max_depth=8)
            except (UnicodeError, ValueError, RecursionError) as exc:
                raise USPPError("PAINTER_REPLY_INVALID", "Painter capability reply is not bounded strict JSON") from exc
            if not isinstance(value, dict) or value.get("request_id") != request_id:
                fail("PAINTER_REPLY_INVALID", "Painter capability reply does not match this probe", category="backend")
            if "error" in value:
                fail("PAINTER_PROBE_FAILED", "Painter could not report the required Python APIs", category="unsupported")
            required = {"schema_version", "kind", "request_id", "pid", "executable", "application_version", "python_api_version",
                        "project_open", "project_path", "project_busy", "project_unsaved", "api"}
            if set(value) != required or value["schema_version"] != "1.0" or value["kind"] != "uspp-painter-capabilities":
                fail("PAINTER_REPLY_INVALID", "Painter capability fields are unsupported", category="backend")
            if type(value["pid"]) is not int or not 1 <= value["pid"] < 2**32 or any(type(value[k]) is not bool for k in ("project_open", "project_busy", "project_unsaved")):
                fail("PAINTER_REPLY_INVALID", "Painter capability values have invalid types", category="backend")
            if any(not isinstance(value[k], str) or not value[k] or len(value[k]) > 32768 for k in ("executable", "application_version", "python_api_version")) or value["project_path"] is not None and (not isinstance(value["project_path"], str) or len(value["project_path"]) > 32768):
                fail("PAINTER_REPLY_INVALID", "Painter capability text is invalid", category="backend")
            if not isinstance(value["api"], dict) or set(value["api"]) != {"texture_export", "texture_inventory", "javascript"} or any(type(v) is not bool for v in value["api"].values()):
                fail("PAINTER_REPLY_INVALID", "Painter API capabilities are invalid", category="backend")
            # Compare returned text only: never follow a server-provided host path.
            if os.path.normcase(os.path.normpath(value["executable"])) not in self._caller_executable_names or self.expected_pid is not None and value["pid"] != self.expected_pid:
                fail("PAINTER_IDENTITY_MISMATCH", "Remote process identity differs from the caller-selected application", category="unsupported")
            check()
            value.update(configured_executable=configured, transport="loopback_remote_scripting", capture_tested=False)
            return PainterCapabilities(value)
