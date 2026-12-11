"""Stable, serializable failures shared by the SDK and command line."""
from dataclasses import asdict, dataclass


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
    def __init__(self, code, message, *, category="invalid", member=None,
                 dataset=None, offset=None):
        self.diagnostic = Diagnostic(code, message, category=category, member=member,
                                     dataset=dataset, offset=offset)
        super().__init__(message)


def fail(code, message, **location):
    raise USPPError(code, message, **location)
