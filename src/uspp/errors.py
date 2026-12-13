"""What can go wrong, and how much work an untrusted file may cause."""
from dataclasses import dataclass, fields


class USPPError(Exception):
    """A stable code, a readable message, and where it happened."""
    def __init__(self, code, message, **where):
        super().__init__(message)
        self.code, self.where = code, where

    def to_dict(self):
        return dict(code=self.code, message=str(self), **self.where)

    @property
    def stops(self):
        """True when the caller's own limit or cancellation ended the work, not a fault in the file."""
        return self.code in ("CANCELLED", "LIMIT")


def fail(code, message, **where):
    raise USPPError(code, message, **where)


def check(cancel):
    if cancel is not None and cancel.is_set():
        fail("CANCELLED", "Operation cancelled")


@dataclass(frozen=True)
class Limits:
    max_total_bytes: int = 32 * 1024**3  # Everything in the archive, uncompressed.
    max_read_bytes: int = 1024**3        # Any one payload held in memory.
    max_json_bytes: int = 16 * 1024**2   # Any JSON document, saved edits, or the ZIP directory.
    max_nodes: int = 20_000_000
    max_depth: int = 64
    max_pixels: int = 16_777_216

    def __post_init__(self):
        for field in fields(self):
            value = getattr(self, field.name)
            if type(value) is not int or value <= 0 or field.name == "max_depth" and value > 128:
                raise ValueError(f"{field.name} is out of range")
