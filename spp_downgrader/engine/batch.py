"""Packs many projects at once. One that fails does not stop the others."""
from concurrent.futures import ProcessPoolExecutor
import contextlib
import io
from multiprocessing import parent_process
import os
from pathlib import Path
import tempfile
from threading import Thread

import h5py

from . import images, native
from .archive import Archive
from .pack import pack
from .trash import recycle


def find(inputs, folder=None, recursive=False):
    """The projects in files and folders, each with the archive it becomes."""
    for path in map(Path, inputs):
        if not path.is_dir():
            yield path, (Path(folder, path.name) if folder else path).with_suffix(".uspp")
            continue
        for directory, below, names in os.walk(path):
            below[:] = sorted(below) if recursive else []
            for source in (Path(directory, name) for name in sorted(names)):
                if source.suffix.lower() == ".spp":
                    yield source, (Path(folder, source.relative_to(path)) if folder else source).with_suffix(".uspp")


def run(inputs, *, folder=None, recursive=False, overwrite=False, recycle_sources=False, dry_run=False, workers=4):
    """Print what happens to each project, and return how many failed."""
    sources, jobs, failed = {}, [], 0
    for source, output in find(inputs, folder, recursive):
        name = os.path.normcase(output.absolute())
        if sources.setdefault(name, source.absolute()) != source.absolute():
            print(f"FAILED   {source}: {sources[name]} already becomes {output}")
            failed += 1
        elif (source, output) not in jobs:
            jobs.append((source, output))
    with ProcessPoolExecutor(workers, initializer=_start) as pool:
        started = [(source, pool.submit(_check if dry_run else _pack, source, output, overwrite, recycle_sources))
                   for source, output in jobs]
        for source, result in started:
            try:
                print(result.result(), flush=True)
            except Exception as problem:
                print(f"FAILED   {source}: {problem}", flush=True)
                failed += 1
    print(f"{len(jobs)} projects, {failed} failed")
    return failed


def _start():
    """Each process works on one project, and must not stay forever when the batch is stopped."""
    def wait():
        parent_process().join()
        os._exit(1)
    images.WORKERS = 1
    Thread(target=wait, daemon=True).start()


def _check(source, output, overwrite, recycle_source):
    if source.suffix.lower() != ".spp" or not source.is_file():
        raise ValueError("this is not a .spp project")
    if output.exists() and not overwrite:
        raise FileExistsError(f"{output} exists already")
    recycled = [str(path) for path, wanted in ((output, output.exists()), (source, recycle_source)) if wanted]
    return f"OK       {source} -> {output}" + (f"; recycles {' and '.join(recycled)}" if recycled else "")


def _pack(source, output, overwrite, recycle_source):
    done = _check(source, output, overwrite, recycle_source)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".uspp-", dir=output.parent) as folder:
        packed = Path(folder, output.name)
        with contextlib.redirect_stdout(io.StringIO()):
            pack(source, packed)
        compare(source, packed)
        if output.exists():
            recycle(output)
        packed.rename(output)
    if recycle_source:
        recycle(source)
    return done


def compare(source, packed):
    """Make sure that the archive holds every byte of the project before anything is thrown away."""
    with h5py.File(source) as file, Archive(packed) as archive:
        for name in archive.datasets:
            with io.BytesIO(archive.data(name)) if archive.image(name) else archive.open(archive.payload(name)) as stored:
                if any(stored.read(len(block)) != block for block in native.read_blocks(file[name])) or stored.read(1):
                    raise ValueError(f"{name} was not stored correctly")
