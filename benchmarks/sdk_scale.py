"""Reproducible synthetic SDK scale/cancellation checks; never opens real projects."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tempfile
import time
import zipfile

MIB = 1024**2
PAYLOAD = "payloads/large.bin"


def _hash(stream):
    digest, size = hashlib.sha256(), 0
    while chunk := stream.read(MIB):
        digest.update(chunk)
        size += len(chunk)
    return dict(sha256=digest.hexdigest(), size=size)


def _file_hash(path):
    with Path(path).open("rb") as source:
        return _hash(source)


def implementation_info(uspp):
    return dict(sdk_version=uspp.__version__, python=platform.python_version())


def make_fixture(directory, *, payload_bytes, datasets, unique_payloads=False, compression="stored"):
    """Independent ZIP writer and byte generator; no SDK fixture/writer involved."""
    directory = Path(directory)
    source = directory / "synthetic.uspp"
    inventory = {"native/dataset-%06d" % index: dict(data_file="payloads/item-%06d.bin" % index if unique_payloads else PAYLOAD, size=payload_bytes,
        is_hbo=False, attributes=dict(index=index, origin="independent synthetic benchmark")) for index in range(datasets)}
    documents = {"manifest.json": dict(format_version=2, created_version=dict(major=12, minor=1),
        benchmark_fixture=True), "datasets.json": inventory, "metadata.json": dict(benchmark=True)}
    expected = {}
    def member(name, size=0):
        info = zipfile.ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
        info.file_size, info.create_system, info.external_attr = size, 3, 0o100644 << 16
        info.compress_type = zipfile.ZIP_STORED if compression == "stored" else zipfile.ZIP_DEFLATED
        return info
    with zipfile.ZipFile(source, "x", compression=zipfile.ZIP_STORED) as output:
        for name, value in documents.items():
            raw = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            output.writestr(member(name), raw)
            expected[name] = dict(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        block = bytes(range(256)) * 4096
        for name in dict.fromkeys(record["data_file"] for record in inventory.values()):
            digest, remaining = hashlib.sha256(), payload_bytes
            with output.open(member(name, payload_bytes), "w", force_zip64=payload_bytes >= 2**31) as target:
                while remaining:
                    chunk = block[:min(remaining, len(block))]
                    target.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
            expected[name] = dict(size=payload_bytes, sha256=digest.hexdigest())
    metadata = dict(kind="independent-synthetic", compression=compression, payload=expected[next(iter(inventory.values()))["data_file"]], members=expected,
                    datasets=datasets, source=_file_hash(source))
    path = directory / "fixture.json"
    path.write_text(json.dumps(metadata), "utf-8")
    return source, path, metadata


def peak_rss():
    """OS-reported lifetime peak resident bytes, not Python allocation tracing."""
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w
        class Counters(c.Structure):
            _fields_ = [("cb", w.DWORD), ("faults", w.DWORD)] + [(name, c.c_size_t) for name in (
                "peak_working", "working", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile")]
        kernel, psapi = c.WinDLL("kernel32", use_last_error=True), c.WinDLL("psapi", use_last_error=True)
        kernel.GetCurrentProcess.restype = w.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [w.HANDLE, c.c_void_p, w.DWORD]
        psapi.GetProcessMemoryInfo.restype = w.BOOL
        value = Counters()
        value.cb = c.sizeof(value)
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), c.byref(value), value.cb):
            raise c.WinError(c.get_last_error())
        return value.peak_working
    import resource
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value if sys.platform == "darwin" else value * 1024)


class CancelAfterStagedBytes:
    """Emit cancellation at the next SDK check after a staged write threshold."""
    def __init__(self, directory, threshold):
        self.directory, self.threshold = directory, threshold
        self.signalled_at, self.staged_bytes = None, 0

    def is_set(self):
        if self.signalled_at is not None:
            return True
        for path in self.directory.glob(".uspp-*"):
            if path.is_file() and path.stat().st_size >= self.threshold:
                self.staged_bytes = path.stat().st_size
                self.signalled_at = time.perf_counter()
                return True
        return False


def _operation(phase, source, workspace, metadata):
    from uspp import Archive, ArchivePolicy, ArchiveWriter, USPPError
    from uspp.exporters import export_json, extract_members
    payload = metadata["payload"]
    if phase == "cancel":
        with zipfile.ZipFile(source) as independent:
            threshold = min(MIB, max(1, independent.getinfo(PAYLOAD).compress_size // 2))
        cancelled = CancelAfterStagedBytes(workspace, threshold)
        destination = workspace / "cancelled.uspp"
        try:
            with Archive.open(source) as archive:
                ArchiveWriter().rewrite(archive, destination, cancel=cancelled)
        except USPPError as error:
            if error.diagnostic.code != "CANCELLED" or cancelled.signalled_at is None:
                raise
        else:
            raise AssertionError("Writer did not observe cancellation during staged writing")
        latency = time.perf_counter() - cancelled.signalled_at
        if destination.exists() or any(workspace.glob(".uspp-*")):
            raise AssertionError("Cancellation left a published/staged file")
        return dict(cancel_response_seconds=latency, staged_threshold_bytes=threshold,
                    observed_staged_bytes=cancelled.staged_bytes, cleanup_verified=True)
    with Archive.open(source) as archive:
        count = sum(1 for _ in archive.iter_datasets())
        if count != metadata["datasets"] or not archive.validate().valid:
            raise AssertionError("Independent fixture inventory was not preserved")
        if phase == "open":
            return dict(dataset_count=count)
        if phase in ("stream", "readinto"):
            digest, size = hashlib.sha256(), 0
            with archive.open_dataset("native/dataset-000000") as reader:
                if phase == "readinto":
                    buffer = bytearray(MIB)
                    while length := reader.readinto(buffer):
                        digest.update(memoryview(buffer)[:length])
                        size += length
                else:
                    while chunk := reader.read(MIB):
                        digest.update(chunk)
                        size += len(chunk)
            if dict(size=size, sha256=digest.hexdigest()) != payload:
                raise AssertionError("SDK stream differs from independently generated bytes")
            return dict(bytes=size, sha256=digest.hexdigest(), buffer_bytes=MIB)
        if phase == "extract":
            extract_members(archive, workspace / "extracted", members=(PAYLOAD,))
            if _file_hash(workspace / "extracted" / PAYLOAD) != payload:
                raise AssertionError("Independent file reader rejected extracted bytes")
            return dict(bytes=payload["size"], sha256=payload["sha256"])
        if phase == "rewrite":
            output = workspace / "rewrite.uspp"
            result = ArchiveWriter().rewrite(archive, output)
            with zipfile.ZipFile(output) as independently_opened:
                actual = {}
                for info in independently_opened.infolist():
                    with independently_opened.open(info) as reader:
                        actual[info.filename] = _hash(reader)
            if actual != metadata["members"] or result["changed_members"]:
                raise AssertionError("Independent ZIP reader rejected no-op preservation")
            return dict(bytes=payload["size"], preserved_members=len(actual))
        if phase == "metadata-export":
            output = workspace / "metadata.json"
            export_json(archive, output, decode=False)
            with output.open(encoding="utf-8") as reader:
                exported = json.load(reader)
            if len(exported["datasets"]) != count or exported["decoded_data"] != "not_requested":
                raise AssertionError("Independent JSON reader rejected metadata-only export")
            with zipfile.ZipFile(source) as independent:
                inventory = json.loads(independent.read("datasets.json"))
            if [d["path"] for d in exported["datasets"]] != list(inventory) or any(
                d["metadata"] != inventory[d["path"]] or d["data_file"] != inventory[d["path"]]["data_file"] for d in exported["datasets"]):
                raise AssertionError("Exported metadata values/references/order differ from the original JSON")
            return dict(dataset_count=count, output_bytes=output.stat().st_size)
        if phase == "buffer-limit":
            try:
                archive.read_dataset("native/dataset-000000")
            except USPPError as error:
                if error.diagnostic.code != "READ_LIMIT":
                    raise
            else:
                if payload["size"] > ArchivePolicy().max_read_bytes:
                    raise AssertionError("Whole-buffer convenience method bypassed its read limit")
            return dict(expected_rejection=payload["size"] > ArchivePolicy().max_read_bytes)
    raise ValueError("Unknown benchmark operation")


def _sdk_root(args):
    if not args.installed:
        root = Path(__file__).resolve().parents[1] / "src"
        sys.path.insert(0, str(root))


def worker(args):
    # Use the same process-job/session release protocol as the native adapter.
    if not sys.stdin.buffer.read(1):
        return 1
    if os.name != "nt":
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (2 * 1024**3, 2 * 1024**3))
    _sdk_root(args)
    from uspp import Archive, ArchiveWriter
    from uspp.exporters import export_json, extract_members
    baseline = peak_rss()
    start = time.perf_counter()
    try:
        metadata = json.loads(Path(args.metadata).read_text("utf-8"))
        detail = _operation(args.worker, Path(args.source), Path(args.work_dir), metadata)
        result = dict(status="passed", details=detail)
    except Exception as error:
        result = dict(status="failed", error_code=getattr(getattr(error, "diagnostic", None), "code", type(error).__name__), message=str(error)[:512])
    result.update(operation=args.worker, operation_seconds=time.perf_counter() - start,
                  baseline_peak_rss_bytes=baseline, peak_rss_bytes=peak_rss())
    result["peak_rss_increase_bytes"] = max(0, result["peak_rss_bytes"] - baseline)
    Path(args.result).write_text(json.dumps(result), "utf-8")
    return 0


def _run_phase(args, phase, source, metadata, case, memory_limit):
    from uspp.backends import BackendPolicy
    from uspp.backends._process import run_worker
    workspace = case / phase
    workspace.mkdir()
    reply = workspace / "result.json"
    command = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", phase,
               "--source", str(source), "--metadata", str(metadata), "--work-dir", str(workspace), "--result", str(reply)]
    if args.installed:
        command.append("--installed")
    fixture = json.loads(Path(metadata).read_text("utf-8"))
    storage = sum(item["size"] for item in fixture["members"].values())
    policy = BackendPolicy(max_milliseconds=int(args.max_phase_seconds * 1000), max_memory_bytes=2 * 1024**3,
                           max_temp_bytes=storage * 4 + 128 * MIB)
    environment = {name: os.environ[name] for name in ("SystemRoot", "WINDIR", "LANG", "LC_ALL") if name in os.environ}
    environment.update(TMP=str(workspace), TEMP=str(workspace), TMPDIR=str(workspace), PATH=str(Path(sys.executable).parent) + os.pathsep + os.defpath)
    start = time.perf_counter()
    try:
        process = run_worker(command, cwd=case, env=environment, policy=policy)
        if process.returncode or not reply.is_file() or reply.stat().st_size > 65536:
            raise RuntimeError("Benchmark worker failed: " + process.stderr.decode("utf-8", "replace")[:512])
        result = json.loads(reply.read_text("utf-8"))
    except Exception as error:
        return dict(operation=phase, status="failed", message=str(error)[:512], process_seconds=time.perf_counter() - start)
    result["process_seconds"] = time.perf_counter() - start
    result["targets"] = dict(max_peak_rss_increase_bytes=memory_limit, max_operation_seconds=args.max_phase_seconds)
    if phase == "cancel":
        result["targets"]["max_cancel_response_seconds"] = 2
    if result["status"] == "passed" and (result["peak_rss_increase_bytes"] > memory_limit or result["operation_seconds"] > args.max_phase_seconds
        or phase == "cancel" and result["details"]["cancel_response_seconds"] > 2):
        result["status"] = "failed"
        result["message"] = "Operation exceeded declared performance target"
    return result


def benchmark(args):
    _sdk_root(args)
    import uspp
    implementation = implementation_info(uspp)
    sizes = args.payload_mib or [256, 1024]
    if args.output and Path(args.output).exists():
        raise FileExistsError("Select a new benchmark report path")
    base = Path(args.work_dir).resolve() if args.work_dir else Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(base).free < max(sizes) * MIB * 4 + 128 * MIB:
        raise OSError("Benchmark needs four times its largest payload plus 128 MiB of free storage")
    cases = []
    with tempfile.TemporaryDirectory(prefix="uspp-scale-", dir=base) as temporary:
        compressions = ("stored", "deflated") if args.compression == "both" else (args.compression,)
        for size, count, unique, compression in [(n * MIB, 1, False, c) for n in sizes for c in compressions] + [(16, args.datasets, True, "stored")]:
            case = Path(temporary) / ("payload-%d-datasets-%d-%s" % (size, count, compression))
            case.mkdir()
            source, metadata, evidence = make_fixture(case, payload_bytes=size, datasets=count, unique_payloads=unique, compression=compression)
            phases = ("open", "metadata-export") if unique else ("open", "stream", "readinto", "extract", "rewrite", "buffer-limit", "cancel")
            results = [_run_phase(args, phase, source, metadata, case, (256 if unique else 64) * MIB) for phase in phases]
            unchanged = _file_hash(source) == evidence["source"]
            cases.append(dict(payload_bytes=size, compression=compression, dataset_count=count, member_count=len(evidence["members"]), source_bytes=source.stat().st_size,
                              fixture_sha256=evidence["source"]["sha256"], source_unchanged=unchanged, operations=results))
            if case.is_symlink() or case.resolve().parent != Path(temporary).resolve():
                raise RuntimeError("Benchmark cleanup target no longer belongs to its private directory")
            shutil.rmtree(case)
    report = dict(schema_version="1.0", kind="uspp-sdk-scale-benchmark", sdk_version=uspp.__version__,
        implementation=implementation,
        status="passed" if all(c["source_unchanged"] and all(r["status"] == "passed" for r in c["operations"]) for c in cases) else "failed",
        environment=dict(system=platform.system(), release=platform.release(), machine=platform.machine(), python=platform.python_version(), installed=args.installed),
        fixture_origin="Independently generated stored/deflated ZIP/JSON/repeated bytes; no Painter project or evaluated pixels",
        cache_state="Uncontrolled OS/filesystem cache; fixture creation and earlier phases may warm caches",
        memory_metric="Lifetime OS peak RSS increase after SDK imports, in a separate process per operation; not Python allocation tracing",
        cases=cases)
    if args.output:
        with Path(args.output).open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
            output.write("\n")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "passed" else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--payload-mib", type=int, action="append", help="Repeat for multiple payload sizes; default 256 and 1024")
    parser.add_argument("--datasets", type=int, default=10000)
    parser.add_argument("--compression", choices=("stored", "deflated", "both"), default="both")
    parser.add_argument("--max-phase-seconds", type=int, default=120)
    parser.add_argument("--work-dir")
    parser.add_argument("--output", help="New JSON report path; never replaces an existing report")
    parser.add_argument("--installed", action="store_true", help="Import an installed SDK instead of this checkout's src")
    parser.add_argument("--worker", choices=("open", "stream", "readinto", "extract", "rewrite", "buffer-limit", "cancel", "metadata-export"), help=argparse.SUPPRESS)
    parser.add_argument("--source", help=argparse.SUPPRESS)
    parser.add_argument("--metadata", help=argparse.SUPPRESS)
    parser.add_argument("--result", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.max_phase_seconds <= 0 or not 1 <= args.datasets <= 50000 or args.payload_mib and (
        len(args.payload_mib) > 4 or len(set(args.payload_mib)) != len(args.payload_mib) or any(not 1 <= n <= 4096 for n in args.payload_mib)):
        parser.error("Use 1..4 unique payload sizes of 1..4096 MiB, 1..50000 datasets, and a positive phase deadline")
    return worker(args) if args.worker else benchmark(args)


if __name__ == "__main__":
    raise SystemExit(main())
