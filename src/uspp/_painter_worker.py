"""Managed application worker; released by run_worker only after isolation."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time


def run(request):
    from uspp._documents import load_document
    from uspp.diagnostics import USPPError, fail
    from uspp.painter_remote import PainterRemote, PainterRemotePolicy

    root = Path(request["workspace"])
    deadline = time.monotonic() + request["max_milliseconds"] / 1000
    remote = PainterRemote(request["executable"], port=request["port"], policy=PainterRemotePolicy(
        max_milliseconds=min(10_000, request["max_milliseconds"]), max_reply_bytes=request["max_result_bytes"]))
    with socket.socket() as connection:
        connection.settimeout(0.2)
        if connection.connect_ex(("127.0.0.1", request["port"])) == 0:
            fail("PAINTER_PORT_IN_USE", "Managed capture requires an unused remote-scripting port", category="unsupported")
    options = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False, cwd=root)
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        options["startupinfo"] = startup
    app = subprocess.Popen([request["executable"], "--enable-remote-scripting"], **options)
    remote.expected_pid = app.pid

    def check():
        if app.poll() is not None:
            fail("PAINTER_EXITED", "The managed application exited before capture completed", category="backend")
        if time.monotonic() >= deadline:
            fail("PAINTER_TIMEOUT", "Managed Painter capture deadline exceeded", category="backend")

    def call(action):
        check()
        payload = {key: request[key] for key in ("native_path", "native", "scope", "selector", "settings", "images")}
        reply = root / ("reply-" + secrets.token_hex(16) + ".json")
        nonce = secrets.token_hex(16)
        payload.update(pid=app.pid, executable_names=sorted(remote._caller_executable_names), action=action,
                       request_id=nonce, reply_path=str(reply))
        code = Path(__file__).with_name("_painter_application.py").read_text("utf-8")
        script = "exec(%r, {})\n" % (code + "\nrun_application_request(json.loads(%r))\n" % json.dumps(payload, ensure_ascii=True))
        try:
            remote._post(script, deadline)
            check()
            if reply.is_symlink() or not reply.is_file() or reply.stat().st_size > request["max_result_bytes"]:
                fail("PAINTER_REPLY_INVALID", "Missing/unsafe/oversized capture reply", category="backend")
            value = load_document(reply)
            if not isinstance(value, dict) or value.get("request_id") != nonce or set(value) not in ({"request_id", "result"}, {"request_id", "error"}):
                fail("PAINTER_REPLY_INVALID", "Capture reply does not match this operation", category="backend")
            if "error" in value:
                message = value["error"]
                known = ("PAINTER_IDENTITY_MISMATCH", "PAINTER_PROJECT_ALREADY_OPEN",
                         "PAINTER_PROJECT_MISMATCH", "PAINTER_NATIVE_CHANGED", "PAINTER_NOT_READY", "PAINTER_PROJECT_MODIFIED",
                         "PAINTER_MATERIAL_MISMATCH", "PAINTER_STACK_MISMATCH", "PAINTER_TILE_MODE_MISMATCH",
                         "PAINTER_CHANNEL_MISSING", "PAINTER_OUTPUT_SCOPE", "PAINTER_OUTPUT_EXISTS", "PAINTER_EXPORT_INCOMPLETE")
                code = next((c for c in known if message == "RuntimeError: " + c), "PAINTER_CAPTURE_FAILED")
                if code == "PAINTER_CAPTURE_FAILED":
                    fail(code, "Painter API rejected capture: " + str(message)[:512], category="backend")
                fail(code, "Managed Painter capture rejected the runtime operation", category="unsupported")
            if not isinstance(value["result"], dict):
                fail("PAINTER_REPLY_INVALID", "Capture reply result must be an object", category="backend")
            return value["result"]
        finally:
            reply.unlink(missing_ok=True)

    try:
        while True:
            check()
            try:
                report = remote.probe().to_dict()
                break
            except USPPError as error:
                if error.diagnostic.code not in ("PAINTER_UNAVAILABLE", "PAINTER_PROBE_FAILED", "PAINTER_TIMEOUT"):
                    raise
                time.sleep(0.1)
        if report["project_open"]:
            fail("PAINTER_PROJECT_ALREADY_OPEN", "Managed application already has an open project", category="unsupported")
        if not all(report["api"].values()):
            fail("PAINTER_CAPTURE_UNAVAILABLE", "Managed application lacks required export APIs", category="unsupported")
        if call("open") != dict(open_dispatched=True):
            fail("PAINTER_REPLY_INVALID", "Painter did not acknowledge project opening", category="backend")
        while True:
            state = call("state")
            if set(state) != {"ready"} or type(state["ready"]) is not bool:
                fail("PAINTER_REPLY_INVALID", "Painter readiness reply is invalid", category="backend")
            if state["ready"]:
                break
            time.sleep(0.1)
        result = call("export")
        result.update(pid=app.pid, configured_executable=report["configured_executable"])
        return result
    finally:
        if app.poll() is None:
            app.terminate()
        app.wait(timeout=10)


def main():
    # The parent establishes the process job/session before this byte arrives.
    if not sys.stdin.buffer.read(1):
        return 1
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from uspp._documents import load_document
    from uspp.diagnostics import USPPError
    request = load_document(sys.argv[1])
    try:
        if os.name != "nt":
            import resource
            resource.setrlimit(resource.RLIMIT_AS, (request["max_memory_bytes"], request["max_memory_bytes"]))
            resource.setrlimit(resource.RLIMIT_FSIZE, (request["max_temp_bytes"], request["max_temp_bytes"]))
        value = dict(status="success", result=run(request))
    except USPPError as error:
        value = dict(status="failed", diagnostic=error.diagnostic.to_dict())
    except Exception as error:
        value = dict(status="failed", diagnostic=dict(code="PAINTER_WORKER_FAILED", message="Managed application worker failed: " + type(error).__name__ + ": " + str(error)[:512],
                                                     severity="error", category="backend"))
    encoded = json.dumps(value, ensure_ascii=True, allow_nan=False).encode("ascii")
    if len(encoded) > request["max_result_bytes"]:
        return 2
    with open(request["result_path"], "xb") as output:
        output.write(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
