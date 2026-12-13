"""Runs uspp_tool, the separate program that reads and writes Painter's own .spp files."""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from .archive import Archive
from .errors import USPPError, check, fail
from .hbo import MAGIC, Document

WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class Plan:
    """What a conversion would do. It can only run when blockers is empty."""
    source: str
    target: str
    direction: str
    losses: list
    blockers: list
    lossy: bool


class Converter:
    """Takes uspp_tool.exe, or uspp_tool.py to run with this Python or the given one."""
    def __init__(self, tool, *, python=sys.executable, timeout=3600):
        self.timeout, tool = timeout, Path(tool).resolve()
        self._command = [str(python), str(tool)] if tool.suffix == ".py" else [str(tool)]

    def _run(self, *arguments, cancel=None):
        process = subprocess.Popen(
            [*self._command, *map(str, arguments)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=os.environ | {"PYTHONIOENCODING": "utf-8"},
            **dict(creationflags=subprocess.CREATE_NO_WINDOW) if WINDOWS else dict(start_new_session=True))
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                output, errors = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                try:
                    check(cancel)
                    if time.monotonic() > deadline:
                        fail("LIMIT", "The conversion took too long")
                except USPPError:
                    if WINDOWS:  # uspp_tool.exe does its work in a child process.
                        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                    process.communicate()
                    raise
        if process.returncode:
            lines = (errors.strip() or output.strip() or f"exit code {process.returncode}").splitlines()
            # A traceback names the cause; the last line may only say that the build failed.
            reasons = re.findall(r"^\w+(?:Error|Exception): (.+)$", errors, re.M) or lines
            fail("CONVERTER_FAILED", f"uspp_tool failed: {reasons[-1]}")
        return output

    @contextmanager
    def packed(self, source, cancel=None):
        """The project as a .uspp file: itself, or a temporary one made from a .spp."""
        if Path(source).suffix.lower() != ".spp":
            yield Path(source).resolve()
            return
        with tempfile.TemporaryDirectory(prefix="uspp-") as directory:
            path = Path(directory) / "project.uspp"
            self._run("pack", Path(source).resolve(), "-o", path, cancel=cancel)
            yield path

    def plan(self, source, target, *, cancel=None):
        """Say what converting to a Painter version would lose, and what prevents it."""
        with self.packed(source, cancel) as path:
            with Archive(path, cancel=cancel) as archive:
                blockers = [str(problem) for problem in archive.problems()]
                if "authored_document" in archive.manifest:
                    blockers.append("The project has SDK edits, which cannot be written into a .spp yet.")
            if blockers:
                return Plan("", target, "", [], blockers, False)
            result = json.loads(self._run("plan", "--uspp", path, "--target", target, cancel=cancel))
        if not result["supported"]:
            blockers.append(f"No conversion path from {result['source_version']} to {result['target_version']}.")
        blockers += [f"{error['dataset']}: {error['message']}" for error in result["migration_errors"]]
        if missing := result["missing_raster_fallbacks"]:
            blockers.append(f"{len(missing)} required raster capture(s) are missing.")
        return Plan(result["source_version"], result["target_version"], result["direction"], result["lost_features"], blockers, result["lossy"])

    def convert(self, source, output, target=None, *, allow_lossy=False, cancel=None):
        """Write a .uspp, or a .spp for a Painter version after checking that copied data survived."""
        output = Path(output).absolute()

        def check_new():
            if output.exists():
                fail("OUTPUT_EXISTS", "Output already exists; choose a new name", path=str(output))
        check_new()
        if output.suffix.lower() != ".uspp" and not target:
            raise ValueError("Converting to a .spp needs a target Painter version")
        with self.packed(source, cancel) as path, tempfile.TemporaryDirectory(prefix=".uspp-", dir=output.parent) as directory:
            built, plan = Path(directory) / output.name, None
            if output.suffix.lower() == ".uspp":
                with Archive(path, cancel=cancel) as archive:
                    archive.write(built)
            else:
                plan = self.plan(path, target, cancel=cancel)
                if plan.blockers:
                    fail("CONVERSION_BLOCKED", " ".join(plan.blockers))
                if plan.lossy and not allow_lossy:
                    fail("CONVERSION_LOSSY", "This conversion loses data; review the plan, then allow it")
                self._run("build", "--uspp", path, "--target", target, "-o", built, cancel=cancel)
                with self.packed(built, cancel) as rebuilt:
                    self._compare(path, rebuilt, plan.direction == "downgrade", cancel)
            check_new()  # The conversion may have taken a while.
            built.rename(output)
        return plan

    @staticmethod
    def _compare(source, rebuilt, downgrade, cancel):
        """A downgrade may drop datasets and rewrite objects and settings; nothing else may change."""
        with Archive(source, cancel=cancel) as before, Archive(rebuilt, cancel=cancel) as after:
            for path in before.datasets:
                if path not in after.datasets and downgrade:
                    continue
                if path in after.datasets:
                    if before.digest(before.member(path)) == after.digest(after.member(path)):
                        continue
                    raw = after.read_dataset(path)
                    if downgrade and raw[:4] == MAGIC:
                        Document(raw, path, cancel=cancel)
                        continue
                    if downgrade and path.endswith(("projectsettings.ini", ".shader", ".spexp")):
                        continue
                fail("CONVERTER_FAILED", "The converter changed data it should have copied", dataset=path)
