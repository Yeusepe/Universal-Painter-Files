"""Strict JSON input, canonical bytes and reusable bundled-schema validators."""
from functools import cache
from importlib.resources import files
import json
import math
from pathlib import Path
from .diagnostics import USPPError, fail
from .models import plain


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail("DUPLICATE_JSON_KEY", "JSON contains duplicate object keys")
        result[key] = value
    return result


def check_depth(text, limit, member=None):
    depth, quoted, escaped = 0, False, False
    for char in text:
        if quoted:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char in "[{":
            depth += 1
            if depth > limit:
                fail("JSON_DEPTH", "JSON nesting exceeds policy", category="policy", member=member)
        elif char in "]}":
            depth -= 1


def _nonfinite(value):
    fail("INVALID_JSON", "Non-finite JSON numbers are unsupported")


def _float(value):
    result = float(value)
    if not math.isfinite(result):
        _nonfinite(value)
    return result


def loads(raw, *, max_depth=64, member=None):
    """Parse already byte-bounded UTF-8 input; callers retain their error context."""
    text = raw.decode("utf-8")
    check_depth(text, max_depth, member)
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=_nonfinite, parse_float=_float)
    except USPPError as exc:
        if member is not None and exc.diagnostic.member is None:
            raise USPPError(exc.diagnostic.code, str(exc), category=exc.diagnostic.category, member=member) from exc
        raise


def load_document(path):
    with Path(path).open("rb") as source:
        raw = source.read(16 * 1024**2 + 1)
    if len(raw) > 16 * 1024**2:
        fail("EXPORT_PLAN_LIMIT", "Export configuration exceeds 16 MiB", category="policy")
    try:
        return loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        fail("EXPORT_PLAN_INVALID", "Export configuration must be bounded strict UTF-8 JSON")


def canonical(value):
    return json.dumps(value, default=plain, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False).encode("ascii")


@cache
def _validators():
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
    schemas = {entry.name: json.loads(entry.read_text("utf-8"))
               for entry in (files("uspp") / "schemas").iterdir() if entry.name.endswith(".json")}
    registry = Registry().with_resources((schema["$id"], Resource.from_contents(schema))
                                         for schema in schemas.values())
    return {name: Draft202012Validator(schema, registry=registry) for name, schema in schemas.items()}


def validate_document(value, filename, code=None):
    from jsonschema.exceptions import ValidationError
    validators = _validators()
    if filename not in validators:
        name, fragment = filename.split("#", 1)
        root = validators[name]
        validators[filename] = root.evolve(schema={"$ref": root.schema["$id"] + "#" + fragment})
    try:
        validators[filename].validate(value)
    except ValidationError as exc:
        message = f"Document does not match {filename} at {list(exc.absolute_path)!r}"
        if code is None:
            raise ValueError(message) from exc
        raise USPPError(code, message) from exc
