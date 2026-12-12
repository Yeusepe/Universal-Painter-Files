"""Strict JSON input and outputs that appear complete or not at all."""
from collections.abc import Mapping
from contextlib import contextmanager
import json
import math
import os
from pathlib import Path
import shutil
import tempfile
from types import MappingProxyType
import unicodedata
from .errors import USPPError, fail


def freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(freeze(v) for v in value)
    return value


def plain(value):
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            fail("DUPLICATE_JSON_KEY", "JSON contains duplicate object keys")
        result[key] = value
    return result


def _number(text):
    value = float(text)
    if not math.isfinite(value):
        fail("INVALID_JSON", "Non-finite JSON numbers are unsupported")
    return value


def _check_depth(text, limit):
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
                fail("JSON_DEPTH", "JSON nesting exceeds the limit", category="policy")
        elif char in "]}":
            depth -= 1


def load_json(raw, *, max_depth=64):
    """Parse bytes the caller has already bounded."""
    try:
        text = raw.decode("utf-8")
        _check_depth(text, max_depth)
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=_number, parse_float=_number)
    except (ValueError, RecursionError) as error:
        raise USPPError("INVALID_JSON", "Malformed UTF-8 JSON document") from error


def _destination(output):
    destination = Path(output).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() or destination.is_symlink():
        fail("OUTPUT_EXISTS", "Output already exists; choose a new destination", category="output")
    return destination


@contextmanager
def staged_file(output):
    """Yield (private path, stream); publish without replacing anything on success."""
    destination = _destination(output)
    handle, name = tempfile.mkstemp(prefix=".uspp-", dir=destination.parent)
    stage = Path(name)
    try:
        with os.fdopen(handle, "w+b") as stream:
            yield stage, stream
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(stage, destination)  # Atomic, and refuses an existing name.
        except FileExistsError as error:
            raise USPPError("OUTPUT_EXISTS", "Output already exists", category="output") from error
        except OSError:  # Some file systems have no hard links.
            _destination(output)
            os.replace(stage, destination)
    finally:
        stage.unlink(missing_ok=True)


@contextmanager
def staged_directory(output):
    """Create a new directory and remove it again if the operation fails."""
    destination = _destination(output)
    destination.mkdir()
    try:
        yield destination
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


class LimitedWriter:
    def __init__(self, stream, budget):
        self.stream, self.budget, self.size = stream, budget, 0

    def write(self, data):
        self.budget.check()
        self.size += len(data)
        if self.size > self.budget.limits.max_output_bytes:
            fail("OUTPUT_LIMIT", "Output exceeds the byte limit", category="policy")
        return self.stream.write(data)

    def flush(self):
        self.stream.flush()


_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
             *(prefix + n for prefix in ("COM", "LPT") for n in "123456789¹²³")}


def portable_key(name):
    """Refuse member names that are unsafe as paths; equal keys collide on some systems."""
    parts = (name[:-1] if name.endswith("/") else name).split("/")
    for part in parts:
        if (part in ("", ".", "..") or part.endswith((" ", "."))
                or any(ord(c) < 32 or c in '\\<>:"|?*' for c in part)
                or part.split(".")[0].upper() in _RESERVED):
            fail("UNSAFE_PATH", "Member cannot be extracted to a portable path", category="output", member=name)
    return unicodedata.normalize("NFC", "/".join(parts)).casefold()
