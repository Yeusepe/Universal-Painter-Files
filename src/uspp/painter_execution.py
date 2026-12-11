"""Opt-in managed Painter capture from a verified prepared native copy."""
from dataclasses import asdict, replace
import os
from pathlib import Path
import sys
import tempfile
import time
from ._painter_application import expected_images
from ._png import png_info
from .backends import BackendPolicy
from .backends._process import run_worker
from .models import ExportBudget, ExportPolicy
from ._documents import canonical, load_document
from .diagnostics import USPPError, fail
from .evaluation import ImageInterpretation, TextureScope
from .evaluation_bundle import EvaluationBundle
from .exporters import _write_json, staged_directory
from .painter_capture import PreparedCapture
from .painter_remote import PainterRemotePolicy
from .resources import FileResourceResolver, ResourcePolicy


def _environment(workspace, executable):
    # Preserve the licensed application's user profile; isolate SDK/Python temp data.
    names = ("SystemRoot", "WINDIR", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "HOME",
             "HOMEDRIVE", "HOMEPATH", "LANG", "LC_ALL", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_RUNTIME_DIR")
    env = {name: os.environ[name] for name in names if name in os.environ}
    temporary = workspace / "temp"
    temporary.mkdir()
    directories = [str(Path(executable).parent), str(Path(sys.executable).parent)]
    if "SystemRoot" in env:
        directories.append(str(Path(env["SystemRoot"]) / "System32"))
    directories.extend(p for p in os.defpath.split(os.pathsep) if p and p != ".")
    env.update(PATH=os.pathsep.join(directories), TMP=str(temporary), TEMP=str(temporary), TMPDIR=str(temporary))
    return env


def capture_painter(archive, prepared_directory, output, *, executable, process_policy=None, cancel=None):
    """Launch an owned app, export selected document-channel PNGs, publish a verified bundle.

    No existing session is reused. This is application evaluation, not visual
    equivalence or authentication of a local remote-scripting endpoint.
    """
    prepared_directory = Path(prepared_directory).resolve()
    job = PreparedCapture.load(prepared_directory)
    body = job.to_dict()
    policy = ExportPolicy(**body["policies"]["export"])
    process_policy = process_policy if process_policy is not None else BackendPolicy(
        max_milliseconds=policy.max_milliseconds, max_memory_bytes=8 * 1024**3)
    if not isinstance(process_policy, BackendPolicy):
        raise TypeError("process_policy must be BackendPolicy")
    policy = replace(policy, max_milliseconds=process_policy.max_milliseconds)
    budget = ExportBudget(policy, cancel)
    job.verify(archive, prepared_directory, policy=policy, cancel=cancel, check=budget.check)
    scope = TextureScope(**body["blueprint"]["scope"])
    executable = Path(executable).absolute()
    resolver = FileResourceResolver({"native": prepared_directory / "project.spp"}, policy=ResourcePolicy(
        max_file_bytes=body["native"]["size"], max_milliseconds=policy.max_milliseconds))
    configured = dict(path=str(executable))
    native = dict(id="native", sha256=body["native"]["sha256"], size=body["native"]["size"])
    if native["size"] >= process_policy.max_temp_bytes:
        fail("CAPTURE_STORAGE_LIMIT", "Native input leaves no temporary capture budget", category="policy")
    with staged_directory(archive, output) as stage:
        with tempfile.TemporaryDirectory(prefix=".work-", dir=stage) as directory:
            workspace = Path(directory)
            copied = workspace / "project.spp"
            with resolver.open("native", expected=native, limit=native["size"], check=budget.check) as source, copied.open("xb") as target:
                while chunk := source.read(resolver.policy.max_read_bytes):
                    target.write(chunk)
            images = stage / "images"
            images.mkdir()
            request = dict(workspace=str(workspace), executable=str(executable), port=60041, native_path=str(copied),
                native=body["native"], selector=body["selector"], scope=scope.to_dict(), settings=body["settings"],
                images=str(images), result_path=str(workspace / "result.json"), max_result_bytes=min(process_policy.max_result_bytes, 16 * 1024**2),
                max_memory_bytes=process_policy.max_memory_bytes, max_temp_bytes=process_policy.max_temp_bytes,
                max_milliseconds=max(1, int((budget.deadline - time.monotonic()) * 1000)))
            protocol = workspace / "request.json"
            protocol.write_bytes(canonical(request))
            budget.check()
            try:
                process = run_worker([str(Path(sys.executable).absolute()), "-I", "-B", str(Path(__file__).with_name("_painter_worker.py")), str(protocol)],
                    cwd=stage, env=_environment(workspace, executable), policy=process_policy, cancel=cancel, deadline=budget.deadline)
            except OSError as error:
                raise USPPError("PAINTER_WORKER_UNAVAILABLE", "Cannot launch the managed capture worker", category="backend") from error
            result_path = workspace / "result.json"
            if process.returncode != 0 or not result_path.is_file() or result_path.is_symlink() or result_path.stat().st_size > request["max_result_bytes"]:
                fail("PAINTER_WORKER_FAILED", "Managed capture returned no bounded result", category="backend")
            reply = load_document(result_path)
            if not isinstance(reply, dict):
                fail("PAINTER_REPLY_INVALID", "Managed capture result must be an object", category="backend")
            if reply.get("status") == "failed" and set(reply) == {"status", "diagnostic"}:
                diagnostic = reply["diagnostic"]
                if not isinstance(diagnostic, dict) or not all(isinstance(diagnostic.get(k), str) for k in ("code", "message", "category")):
                    fail("PAINTER_REPLY_INVALID", "Managed capture error is invalid", category="backend")
                raise USPPError(diagnostic["code"], diagnostic["message"], category=diagnostic["category"])
            if reply.get("status") != "success" or set(reply) != {"status", "result"}:
                fail("PAINTER_REPLY_INVALID", "Managed capture result is invalid", category="backend")
            runtime = reply["result"]
            required = {"application_version", "python_api_version", "root_path", "available_channels", "export_status", "images", "pid", "configured_executable"}
            if (not isinstance(runtime, dict) or set(runtime) != required or runtime["images"] != expected_images(scope.to_dict())
                or type(runtime["pid"]) is not int or runtime["pid"] <= 0 or runtime["configured_executable"] != configured or runtime["export_status"] != "Success"
                or any(not isinstance(runtime[k], str) or not runtime[k] or len(runtime[k]) > 8192 for k in ("application_version", "python_api_version", "root_path"))
                or not isinstance(runtime["available_channels"], list) or len(runtime["available_channels"]) > 128
                or any(not isinstance(c, str) or len(c) > 128 for c in runtime["available_channels"])):
                fail("PAINTER_REPLY_INVALID", "Managed runtime/scope evidence is invalid", category="backend")
            budget.check()
            if resolver.inspect("native", limit=native["size"], check=budget.check) != native:
                fail("STALE_CAPTURE", "Prepared native input changed during capture", category="unsupported")
            actual = list(images.iterdir())
            if {p.name for p in actual} != {i["filename"] for i in runtime["images"]} or any(p.is_symlink() or not p.is_file() for p in actual):
                fail("PAINTER_OUTPUT_SCOPE", "Captured file inventory differs from the selected images", category="unsupported")
            image_resolver = FileResourceResolver({p.stem: p for p in actual}, policy=ResourcePolicy(
                max_file_bytes=policy.max_image_bytes, max_milliseconds=policy.max_milliseconds))
            entries, files, total = [], {}, 0
            for item in runtime["images"]:
                budget.check()
                filename, channel = item["filename"], item["channel"]
                resource_id = Path(filename).stem
                with image_resolver.open(resource_id, limit=min(policy.max_image_bytes, policy.max_total_image_bytes - total), check=budget.check) as source:
                    raw = bytearray()
                    while chunk := source.read(image_resolver.policy.max_read_bytes):
                        raw.extend(chunk)
                    binding = source.binding()
                total += binding["size"]
                info = png_info(raw, max_pixels=policy.max_image_pixels, check=budget.check)
                expected_type = 2 if channel in ("base_color", "normal") else 0
                if (info["bit_depth"] != body["settings"]["bit_depth"] or info["color_type"] != expected_type
                    or (info["width"], info["height"]) != (2 ** body["settings"]["resolution_log2"],) * 2):
                    fail("PAINTER_IMAGE_MISMATCH", "Captured PNG depth/components/resolution differ from prepared settings", category="unsupported")
                files[resource_id] = "images/" + filename
                entries.append(dict(channel=channel, tile=item["tile"], resource_id=resource_id, size=binding["size"],
                    interpretation=ImageInterpretation(sha256=binding["sha256"], **body["settings"]["interpretations"][channel]).to_dict()))
            producer = dict(id="uspp-managed-painter", version=runtime["application_version"],
                evidence="Owned application exported the selected document channels; interpretations are caller assertions; visual equivalence untested")
            bundle = EvaluationBundle.from_dict(dict(body["blueprint"], status="complete", images=entries, producer=producer))
            bundle.save(stage / "evaluated-images.json")
            _save(stage / "resources.json", dict(schema_version="1.0", files=files), policy.max_output_bytes)
            result = dict(schema_version="1.0", kind="uspp-painter-capture", status="complete", job_id=body["job_id"],
                source=body["blueprint"]["source"], native=body["native"], runtime={k: v for k, v in runtime.items() if k != "images"},
                scope=scope.to_dict(), settings=body["settings"], process_policy=asdict(process_policy),
                evaluated_images="evaluated-images.json", resource_map="resources.json", visual_equivalence="not_tested")
            _save(stage / "capture.json", result, policy.max_output_bytes)
            output_size = sum(p.stat().st_size for p in stage.rglob("*") if p.is_file() and workspace not in p.parents)
            if output_size > policy.max_output_bytes:
                fail("CAPTURE_OUTPUT_LIMIT", "Captured bundle exceeds output policy", category="policy")
        if archive._fingerprint(budget.check) != body["blueprint"]["source"]:
            fail("STALE_CAPTURE", "Source changed before capture publication", category="unsupported")
        budget.check()
    return result


def _save(path, value, limit):
    with path.open("xb") as output:
        _write_json(output, value, limit)
