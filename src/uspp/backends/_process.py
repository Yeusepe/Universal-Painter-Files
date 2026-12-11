"""Bounded subprocess execution; this supplies isolation, not a filesystem sandbox."""
from dataclasses import dataclass, fields
import os
from pathlib import Path
import signal
import subprocess
import threading
import time
from ..diagnostics import USPPError, fail


@dataclass(frozen=True)
class BackendPolicy:
    max_milliseconds: int = 120_000
    max_output_bytes: int = 2 * 1024**2
    max_result_bytes: int = 16 * 1024**2
    max_temp_bytes: int = 8 * 1024**3
    max_memory_bytes: int = 2 * 1024**3
    max_image_pixels: int = 16_777_216

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field.name} must be a positive integer")


class _WindowsJob:
    def __init__(self, process, memory_limit):
        import ctypes as c
        from ctypes import wintypes as w

        class Basic(c.Structure):
            _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong),
                        ("flags", w.DWORD), ("min_working", c.c_size_t), ("max_working", c.c_size_t),
                        ("processes", w.DWORD), ("affinity", c.c_size_t),
                        ("priority", w.DWORD), ("scheduling", w.DWORD)]

        class IO(c.Structure):
            _fields_ = [(name, c.c_ulonglong) for name in ("reads", "writes", "other", "read_bytes", "write_bytes", "other_bytes")]

        class Extended(c.Structure):
            _fields_ = [("basic", Basic), ("io", IO), ("process_memory", c.c_size_t),
                        ("job_memory", c.c_size_t), ("peak_process", c.c_size_t), ("peak_job", c.c_size_t)]

        self.kernel = c.WinDLL("kernel32", use_last_error=True)
        signatures = {
            "CreateJobObjectW": ([c.c_void_p, w.LPCWSTR], w.HANDLE),
            "SetInformationJobObject": ([w.HANDLE, c.c_int, c.c_void_p, w.DWORD], w.BOOL),
            "OpenProcess": ([w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
            "AssignProcessToJobObject": ([w.HANDLE, w.HANDLE], w.BOOL),
            "TerminateJobObject": ([w.HANDLE, w.UINT], w.BOOL),
            "CloseHandle": ([w.HANDLE], w.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = args, result
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        try:
            limits = Extended()
            # JOB_MEMORY | KILL_ON_JOB_CLOSE; descendants cannot break away.
            limits.basic.flags = 0x200 | 0x2000
            limits.job_memory = memory_limit
            if not self.kernel.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)):
                raise c.WinError(c.get_last_error())
            handle = self.kernel.OpenProcess(0x100 | 0x1, False, process.pid)
            if not handle:
                raise c.WinError(c.get_last_error())
            try:
                if not self.kernel.AssignProcessToJobObject(self.handle, handle):
                    raise c.WinError(c.get_last_error())
            finally:
                self.kernel.CloseHandle(handle)
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.handle:
            self.kernel.TerminateJobObject(self.handle, 1)
            self.kernel.CloseHandle(self.handle)
            self.handle = None


def _disk_usage(root, limit):
    total, count, pending = 0, 0, [Path(root)]
    while pending:
        directory = pending.pop()
        try:
            entries = os.scandir(directory)
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                count += 1
                if count > 100_000:
                    fail("BACKEND_DISK_LIMIT", "Backend temporary entry count exceeded", category="policy")
                if entry.is_symlink():
                    fail("BACKEND_TEMP_LINK", "Backend created a symbolic link in private storage", category="backend")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(entry.path)
                else:
                    try:
                        total += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        continue
                    if total > limit:
                        fail("BACKEND_DISK_LIMIT", "Backend temporary storage limit exceeded", category="policy")
    return total


@dataclass(frozen=True)
class ProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes


def run_worker(command, *, cwd, env, policy, cancel=None, deadline=None):
    """The worker must wait for one stdin byte before performing backend work."""
    if cancel is not None and cancel.is_set():
        fail("BACKEND_CANCELLED", "Backend operation cancelled", category="cancelled")
    if deadline is None:
        deadline = time.monotonic() + policy.max_milliseconds / 1000
    if time.monotonic() >= deadline:
        fail("BACKEND_TIMEOUT", "Backend deadline exceeded", category="backend")
    kwargs = dict(cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                  stderr=subprocess.PIPE, shell=False)
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(command, **kwargs)
    job, threads = None, []
    lock = threading.Lock()
    buffers = [bytearray(), bytearray()]
    remaining = policy.max_output_bytes

    def drain(pipe, buffer):
        nonlocal remaining
        try:
            while chunk := pipe.read(4096):
                with lock:
                    take = min(len(chunk), remaining)
                    buffer.extend(chunk[:take])
                    remaining -= take
        finally:
            pipe.close()

    def stop():
        if job is not None:
            job.close()
        elif os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.kill()

    try:
        if os.name == "nt":
            try:
                job = _WindowsJob(process, policy.max_memory_bytes)
            except OSError as exc:
                raise USPPError("BACKEND_ISOLATION", "Cannot establish the Windows process job", category="backend") from exc
        for pipe, buffer in zip((process.stdout, process.stderr), buffers):
            thread = threading.Thread(target=drain, args=(pipe, buffer), daemon=True)
            thread.start()
            threads.append(thread)
        try:
            process.stdin.write(b"\n")
            process.stdin.close()
        except BrokenPipeError:
            pass
        next_disk_check = 0
        while process.poll() is None:
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                fail("BACKEND_CANCELLED", "Backend operation cancelled", category="cancelled")
            if now > deadline:
                fail("BACKEND_TIMEOUT", "Backend deadline exceeded", category="backend")
            if now >= next_disk_check:
                _disk_usage(cwd, policy.max_temp_bytes)
                next_disk_check = now + 1
            time.sleep(0.02)
        # Kill descendants even when the main process exited successfully.
        stop()
        for thread in threads:
            thread.join(timeout=5)
            if thread.is_alive():
                fail("BACKEND_PIPE", "Backend output pipe did not close", category="backend")
        _disk_usage(cwd, policy.max_temp_bytes)
        return ProcessResult(process.returncode, bytes(buffers[0]), bytes(buffers[1]))
    finally:
        stop()
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        process.wait(timeout=10)
        for thread in threads:
            thread.join(timeout=5)
        for pipe in (process.stdout, process.stderr):
            if not pipe.closed:
                pipe.close()
