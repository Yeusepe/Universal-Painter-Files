"""Run the separate uspp_tool converter, which reads and writes Painter's own .spp files."""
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
from .codecs.hbo import decode_hbo, is_hbo
from .errors import USPPError, fail

# Text datasets the converter is allowed to rewrite during a downgrade.
_REWRITTEN = ("projectsettings.ini", ".shader", ".spexp")


@dataclass(frozen=True)
class ConversionPlan:
    source_version: str
    target_version: str
    direction: str
    losses: tuple[str, ...]
    blockers: tuple[str, ...]
    lossy: bool

    @property
    def blocked(self):
        return bool(self.blockers)


def _stop(process):
    if os.name == "nt":  # A packaged uspp_tool.exe runs its work in a child process.
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True)
    else:
        os.killpg(process.pid, signal.SIGKILL)


class Converter:
    """Point it at uspp_tool.exe, or at uspp_tool.py plus a Python that has its dependencies."""
    def __init__(self, tool, *, python=None, timeout=3600):
        self.tool, self.timeout = Path(tool).resolve(), timeout
        self._command = [str(python or sys.executable), str(self.tool)] if self.tool.suffix == ".py" else [str(self.tool)]

    def _run(self, *arguments, cancel=None):
        options = {} if os.name == "nt" else dict(start_new_session=True)
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            process = subprocess.Popen([*self._command, *map(str, arguments)], stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                                       errors="replace", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env=os.environ | {"PYTHONIOENCODING": "utf-8"}, **options)
        except OSError as error:
            raise USPPError("CONVERTER_MISSING", f"Cannot run {self.tool}", category="missing_resource") from error
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                output, errors = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                cancelled = cancel is not None and cancel.is_set()
                if cancelled or time.monotonic() > deadline:
                    _stop(process)
                    process.communicate()
                    if cancelled:
                        fail("CANCELLED", "Conversion cancelled", category="cancelled")
                    fail("CONVERTER_TIMEOUT", "Conversion exceeded its time limit", category="policy")
        if process.returncode:
            lines = (errors.strip() or output.strip() or f"exit code {process.returncode}").splitlines()
            # A traceback names the cause; the last line may only say that the build failed.
            reasons = re.findall(r"^\w+(?:Error|Exception): (.+)$", errors, re.M) or lines
            fail("CONVERTER_FAILED", f"uspp_tool failed: {reasons[-1]}", category="backend")
        return output

    def _new(self, output):
        if Path(output).exists():
            fail("OUTPUT_EXISTS", "Output already exists; choose a new destination", category="output")
        return Path(output).absolute()

    def pack(self, source, output, *, cancel=None):
        """Turn a .spp into a .uspp."""
        output = self._new(output)
        self._run("pack", Path(source).resolve(), "-o", output, cancel=cancel)
        return output

    def plan(self, source, target, *, cancel=None):
        """Report what building a .uspp for a Painter version would lose or cannot do."""
        with Archive.open(source, cancel=cancel) as archive:
            blockers = [d.message for d in archive.validate(verify_hashes=True).diagnostics if d.severity == "error"]
            if archive.manifest.get("authored_document") is not None:
                blockers.append("The project has SDK edits, which cannot be written into a .spp yet.")
        if blockers:
            return ConversionPlan("", str(target), "", (), tuple(blockers), False)
        try:
            result = json.loads(self._run("plan", "--uspp", Path(source).resolve(), "--target", target, cancel=cancel))
            if not result["supported"]:
                blockers.append(f"No conversion path from {result['source_version']} to {result['target_version']}.")
            blockers += [f"{e['dataset']}: {e['message']}" for e in result["migration_errors"]]
            if result["missing_raster_fallbacks"]:
                blockers.append(f"{len(result['missing_raster_fallbacks'])} required raster capture(s) are missing.")
            return ConversionPlan(result["source_version"], result["target_version"], result["direction"],
                                  tuple(result["lost_features"]), tuple(blockers), result["lossy"])
        except (ValueError, KeyError, TypeError) as error:
            raise USPPError("CONVERTER_PROTOCOL", "uspp_tool returned an unexpected plan", category="backend") from error

    def build(self, source, output, target, *, allow_lossy=False, cancel=None):
        """Build a .spp from a .uspp, then check that untouched data survived. Returns the plan."""
        output = self._new(output)
        plan = self.plan(source, target, cancel=cancel)
        if plan.blocked:
            fail("CONVERSION_BLOCKED", " ".join(plan.blockers), category="unsupported")
        if plan.lossy and not allow_lossy:
            fail("LOSS_APPROVAL_REQUIRED", "This conversion loses data; review plan() and pass allow_lossy=True", category="unsupported")
        with tempfile.TemporaryDirectory(prefix=".uspp-", dir=output.parent) as directory:
            built, check = Path(directory) / output.name, Path(directory) / "check.uspp"
            self._run("build", "--uspp", Path(source).resolve(), "--target", target, "-o", built, cancel=cancel)
            self.pack(built, check, cancel=cancel)
            self._verify(source, check, plan.direction == "downgrade", cancel)
            self._new(output)
            os.replace(built, output)
        return plan

    @staticmethod
    def _verify(source, check, downgrade, cancel):
        with Archive.open(source, cancel=cancel) as before, Archive.open(check, cancel=cancel) as after:
            for path, info in before.datasets.items():
                if path not in after.datasets:
                    if downgrade:  # Renamed or intentionally dropped by the profile.
                        continue
                    fail("BUILD_VERIFY", "The built project is missing a dataset", category="backend", dataset=path)
                built = after.datasets[path].data_file
                if before.digest(info.data_file) == after.digest(built):
                    continue
                raw = after.read_member(built)
                if not downgrade or not (is_hbo(raw) or path.endswith(_REWRITTEN)):
                    fail("BUILD_VERIFY", "The converter changed data it should have copied", category="backend", dataset=path)
                if is_hbo(raw):
                    decode_hbo(raw, visitor=lambda node: {"node_id": 0}, cancel=cancel)

    def convert(self, source, output, target, *, allow_lossy=False, cancel=None):
        """Convert a .spp or .uspp to a .spp for another Painter version."""
        if Path(source).suffix.lower() != ".spp":
            return self.build(source, output, target, allow_lossy=allow_lossy, cancel=cancel)
        with tempfile.TemporaryDirectory(prefix="uspp-") as directory:
            packed = self.pack(source, Path(directory) / "source.uspp", cancel=cancel)
            return self.build(packed, output, target, allow_lossy=allow_lossy, cancel=cancel)
