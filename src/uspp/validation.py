"""Validation reports distinguish structural support from byte verification."""
from dataclasses import dataclass
from .diagnostics import Diagnostic


@dataclass(frozen=True)
class ValidationReport:
    diagnostics: tuple[Diagnostic, ...]
    checked: tuple[str, ...] = ("inventory", "references")
    verified_members: int = 0
    verified_hashes: int = 0

    @property
    def status(self):
        errors = [d for d in self.diagnostics if d.severity == "error"]
        if any(d.category != "unsupported" for d in errors):
            return "invalid"
        return "unsupported" if errors else "valid"

    @property
    def valid(self):
        return self.status == "valid"

    def to_dict(self):
        return dict(status=self.status, valid=self.valid, checked=list(self.checked),
                    verified_members=self.verified_members, verified_hashes=self.verified_hashes,
                    diagnostics=[d.to_dict() for d in self.diagnostics])
