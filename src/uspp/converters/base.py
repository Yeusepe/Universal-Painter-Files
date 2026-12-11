"""Explicitly registered converter contracts and reviewable semantic export plans."""
from dataclasses import dataclass
import hashlib
import re
from typing import Protocol
from .._documents import canonical, check_depth, load_document, validate_document
from ..diagnostics import fail
from ..exporters import _write_json, staged_file
from ..models import ArchivePolicy, DecodePolicy, ExportPolicy, freeze, plain


@dataclass(frozen=True)
class ExportPlan:
    payload: dict

    def __post_init__(self):
        try:
            value = plain(self.payload)
            validate_document(value, "export-plan.schema.json", "EXPORT_PLAN_INVALID")
            body = {k: v for k, v in value.items() if k != "plan_id"}
            encoded = canonical(body)
            if hashlib.sha256(encoded).hexdigest() != value["plan_id"] or len(encoded) > 16 * 1024**2:
                fail("EXPORT_PLAN_INVALID", "Plan content identifier or size does not match")
            check_depth(encoded.decode("ascii"), 64)
            for name, model in (("archive", ArchivePolicy), ("decode", DecodePolicy), ("export", ExportPolicy)):
                model(**value["policies"][name])
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            fail("EXPORT_PLAN_INVALID", "Malformed semantic export plan")
        object.__setattr__(self, "payload", freeze(value))

    @classmethod
    def create(cls, body):
        result = plain(body)
        result["plan_id"] = hashlib.sha256(canonical(body)).hexdigest()
        return cls(result)

    @classmethod
    def from_dict(cls, value):
        return cls(value)

    @classmethod
    def load(cls, path):
        return cls.from_dict(load_document(path))

    def save(self, path):
        with staged_file(None, path) as stream:
            _write_json(stream, self.to_dict(), 16 * 1024**2)

    @property
    def plan_id(self):
        return self.payload["plan_id"]

    @property
    def status(self):
        return self.payload["status"]

    @property
    def blocked(self):
        return self.status == "blocked"

    @property
    def losses(self):
        return self.payload["losses"]

    @property
    def diagnostics(self):
        return self.payload["diagnostics"]

    def to_dict(self):
        return plain(self.payload)


class Converter(Protocol):
    def capabilities(self) -> dict: ...

    def analyze(self, archive, scope, *, provider=None, cancel=None) -> ExportPlan: ...

    def convert(self, archive, plan, output, *, provider=None, allow_lossy=False, cancel=None) -> dict: ...


class ConverterRegistry:
    """Only caller-registered instances execute; archive text never loads code."""
    def __init__(self):
        self._converters = {}

    def register(self, converter):
        capabilities = converter.capabilities()
        name = capabilities.get("id")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name):
            raise ValueError("converter id must be a stable lowercase identifier")
        if name in self._converters:
            raise ValueError(f"converter already registered: {name}")
        if not callable(getattr(converter, "analyze", None)) or not callable(getattr(converter, "convert", None)):
            raise TypeError("converter must implement analyze and convert")
        self._converters[name] = converter

    def get(self, name):
        if name not in self._converters:
            fail("CONVERTER_UNAVAILABLE", "No caller-registered converter supports this target", category="unsupported")
        return self._converters[name]

    def capabilities(self):
        return [plain(c.capabilities()) for c in self._converters.values()]
