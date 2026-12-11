"""Protect native inputs and publish completed standalone-engine outputs."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile


def check_source_destination(source, output):
    source, output = Path(source), Path(output)
    if output.resolve() == source.resolve() or (output.exists() and os.path.samefile(source, output)):
        raise ValueError("Output cannot replace the source project")


@contextmanager
def atomic_output(source, output):
    check_source_destination(source, output)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".uspp-", suffix=output.suffix, dir=output.parent)
    os.close(fd)
    temporary = Path(name)
    try:
        yield temporary
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
