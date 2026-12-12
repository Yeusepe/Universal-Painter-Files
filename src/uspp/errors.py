"""Failures, operation limits and the budget that enforces them."""
from dataclasses import asdict, dataclass, fields
import time


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    severity: str = "error"
    category: str = "invalid"
    member: str | None = None
    dataset: str | None = None
    offset: int | None = None

    def to_dict(self):
        return asdict(self)


class USPPError(Exception):
    def __init__(self, code, message, **details):
        self.diagnostic = Diagnostic(code, message, **details)
        super().__init__(message)


def fail(code, message, **details):
    raise USPPError(code, message, **details)


@dataclass(frozen=True)
class Limits:
    """Bounds for untrusted input. Lower them when opening files you do not control."""
    max_archive_bytes: int = 64 * 1024**3
    max_directory_bytes: int = 16 * 1024**2
    max_entries: int = 100_000
    max_member_bytes: int = 8 * 1024**3
    max_total_bytes: int = 32 * 1024**3
    max_read_bytes: int = 64 * 1024**2
    max_json_bytes: int = 16 * 1024**2
    max_depth: int = 64
    max_decode_bytes: int = 1024**3
    max_nodes: int = 100_000_000
    max_items: int = 10_000_000
    max_string_bytes: int = 16 * 1024**2
    max_types: int = 20_000
    max_pixels: int = 16_777_216
    max_output_bytes: int = 64 * 1024**3
    max_seconds: int = 3600

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{field.name} must be a positive integer")
        # Recursive parsing needs headroom under Python's stack limit.
        if self.max_depth > 128:
            raise ValueError("max_depth cannot exceed 128")


class Budget:
    """Time, cancellation and decode counters shared by one operation."""
    def __init__(self, limits=None, cancel=None):
        self.limits, self.cancel = limits or Limits(), cancel
        self.deadline = time.monotonic() + self.limits.max_seconds
        self.nodes = 0

    def check(self):
        if self.cancel is not None and self.cancel.is_set():
            fail("CANCELLED", "Operation cancelled", category="cancelled")
        if time.monotonic() > self.deadline:
            fail("TIME_LIMIT", "Operation exceeded its time limit", category="policy")

    def claim_node(self, depth):
        self.check()
        if depth > self.limits.max_depth:
            fail("HBO_DEPTH_LIMIT", "HBO nesting exceeds the limit", category="policy")
        if self.nodes >= self.limits.max_nodes:
            fail("HBO_NODE_LIMIT", "HBO node count exceeds the limit", category="policy")
        self.nodes += 1
