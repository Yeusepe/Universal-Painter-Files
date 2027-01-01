#!/usr/bin/env python3
"""Converts Adobe Substance 3D Painter projects to older versions. The Painter plugin and the SDK run it.

  pack        project.spp -o project.uspp                     store a project in a universal archive
  info        --uspp project.uspp                             show which version saved it
  plan        --uspp project.uspp --target 10                 show what a conversion would lose, as JSON
  build       --uspp project.uspp --target 10 -o new.spp      build a project for a version
  convert     project.spp --target 10 -o new.spp              pack and build at once
  batch       projects… [-o folder]                           pack many projects or folders at once
  raster-plan project.spp -o plan.json                        list the pixels to capture before packing
"""
import multiprocessing

multiprocessing.freeze_support()  # The bundled program starts itself again to convert images. This comes before slow imports.

import argparse
import contextlib
import gc
import json
from pathlib import Path
import sys
import tempfile
import traceback

import h5py

from engine import batch, capture_plan, hbo, losses, profile, settings, shaders
from engine.archive import BUDGET, FORMAT, Archive, summarize
from engine.build import build
from engine.migrate import Migration
from engine.pack import TOOL_VERSION, pack

NEWER = "this .uspp was saved by a newer version of Universal SPP; update the plugin to open it"
SDK_EDITS = "this .uspp has SDK edits, which cannot be written into a .spp yet"


def fail(message, code=2):
    print(f"error: {message}", file=sys.stderr)
    return code


def direction(source, target):
    """What a conversion does, its steps if it goes down, and whether it is possible."""
    source, target = (profile.version_key(profile.version_label(version)) for version in (source, target))
    if target >= source:
        return "exact" if target == source else "native_upgrade", None, True
    steps = profile.load(*(".".join(map(str, version[:2])).removesuffix(".0") for version in (source, target)))
    return "downgrade", steps, steps is not None


def problem_with(archive):
    if archive.format > FORMAT:
        return NEWER
    if archive.manifest.get("authored_document") is not None:
        return SDK_EDITS
    if not archive.version:
        return "no created_version in .uspp"


def cmd_pack(args):
    budget = BUDGET if args.raster_budget_mb is None else args.raster_budget_mb * 1024 * 1024
    pack(args.input, args.output, captures=args.raster_capture_dir, budget=budget)
    return 0


def cmd_info(args):
    with Archive(args.uspp) as archive:
        version = archive.version
        print(json.dumps({"created_version": version and profile.version_label(version), "source_revision": version}
                         | {key: archive.manifest.get(key) for key in (
                             "supported_versions", "tool_version", "source_file")} | {"format_version": archive.format}, indent=2))
    return 0


def cmd_plan(args):
    with Archive(args.uspp) as archive:
        if problem := problem_with(archive):
            print(json.dumps({"error": problem}))
            return 2
        target = profile.version_label(args.target)
        kind, steps, supported = direction(archive.version, target)
        with contextlib.redirect_stdout(sys.stderr):  # Only the JSON goes to the plugin.
            lost, requests, errors = find_losses(archive, steps, target) if steps else ([], [], [])
        captures = summarize(archive.captures, requests) if steps else {
            "raster_required": False, "raster_available": False, "missing_raster_fallbacks": [], "editable_loss": []}
        print(json.dumps({
            "direction": kind,
            "supported": supported,
            "blocked": bool(errors),
            "migration_errors": errors,
            "lossy": bool(lost or requests),
            "lost_features": lost,
            "raster_requests": requests,
            "source_version": profile.version_label(archive.version),
            "source_revision": archive.version,
            "target_version": target,
            "tool_version": TOOL_VERSION,
        } | captures, indent=2))
    return 0


def find_losses(archive, steps, target):
    """Convert every stream without keeping the result, to know exactly what this project loses."""
    lost, requests, errors = losses.general_losses(steps), [], []
    if not steps.registry and any(shaders.is_shader(name) and shaders.uses_openpbr(archive.data(name))
                                  for name in archive.datasets):
        lost.append(shaders.OPENPBR_LOSS)
    for name in archive.datasets:
        if not archive.is_hbo(name):
            continue
        data = archive.data(name)
        try:
            if name in capture_plan.DATASETS:
                requests += capture_plan.plan(hbo.read(data)[0], steps, name, target)
            migration = Migration(name, data, steps)
            lost += migration.losses + migration.doubts
        except ValueError as problem:
            errors.append({"dataset": name, "message": str(problem)})
    return lost, requests, errors


def cmd_raster_plan(args):
    with h5py.File(args.input) as file:
        version = settings.read_version(file[settings.DATASET][()].tobytes()) if settings.DATASET in file else None
        streams = {name: file[name][()].tobytes() for name in capture_plan.DATASETS if name in file}
    if not version:
        print(json.dumps({"error": "could not detect source Painter version"}))
        return 2
    source = profile.version_label(f"{version['major']}.{version['minor']}")
    targets = [profile.version_label(target.strip()) for target in args.targets.split(",") if target.strip()] \
        if args.targets != "all-lower" else profile.versions_below(source)[1:]
    roots = {name: hbo.read(data)[0] for name, data in streams.items() if hbo.is_hbo(data)}
    requests, warnings = [], []
    for target in targets:
        _, steps, _ = direction(source, target)
        if not steps:
            warnings.append(f"no downgrade path from v{source} to v{target}")
            continue
        for name, root in roots.items():
            requests += capture_plan.plan(root, steps, name, target)
    text = json.dumps({"version": 1, "source": args.input, "source_version": source, "targets": targets,
                       "requests": capture_plan.merge(requests), "assets": [], "warnings": warnings}, indent=2)
    if args.output:
        Path(args.output).write_text(text, "utf-8")
    else:
        print(text)
    return 0


def cmd_build(args):
    with Archive(args.uspp) as archive:
        problem, version = problem_with(archive), archive.version
    if problem:
        return fail(problem)
    target = profile.version_label(args.target)
    _, steps, supported = direction(version, target)
    if not supported:
        return fail(f"no conversion path from v{profile.version_label(version)} to v{target}", 3)
    if steps and steps.target != target:
        print(f"v{target} requested -> building for v{steps.target}, which v{target} opens")
    try:
        build(args.uspp, args.output, profile=steps, target=target)
    except Exception:
        traceback.print_exc()
        return fail("build failed", 1)
    print(f"built -> {args.output}")
    return 0


def cmd_convert(args):
    if Path(args.output).exists() and Path(args.output).samefile(args.input):
        raise ValueError("The output cannot replace the source project")
    with tempfile.TemporaryDirectory() as folder:
        args.uspp = args.keep_uspp or str(Path(folder, "project.uspp"))
        cmd_pack(argparse.Namespace(**vars(args) | {"output": args.uspp}))
        return cmd_build(args)


def cmd_batch(args):
    options = {name: value for name, value in vars(args).items() if name != "run"}
    return int(batch.run(options.pop("inputs"), **options) > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(required=True)

    def command(run, *arguments):
        added = commands.add_parser(run.__name__.removeprefix("cmd_").replace("_", "-"))
        added.set_defaults(run=run)
        for names, options in arguments:
            added.add_argument(*names, **options)

    def argument(*names, **options):
        return names, options

    project, uspp = argument("input"), argument("--uspp", required=True)
    target, output = argument("--target", required=True), argument("-o", "--output", required=True)
    captures = argument("--raster-capture-dir"), argument("--raster-budget-mb", type=int)
    command(cmd_pack, project, output, *captures)
    command(cmd_info, uspp)
    command(cmd_plan, uspp, target)
    command(cmd_build, uspp, target, output)
    command(cmd_convert, project, target, output, *captures, argument("--keep-uspp"))
    command(cmd_batch, argument("inputs", nargs="+", help=".spp files and folders"),
            argument("-o", "--output-folder", dest="folder", help="instead of beside each project"),
            argument("-r", "--recursive", action="store_true", help="also look in the folders inside"),
            argument("--overwrite", action="store_true", help="recycle a .uspp that exists and replace it"),
            argument("--recycle-sources", action="store_true", help="recycle each .spp once its .uspp is checked"),
            argument("--dry-run", action="store_true", help="only show what would happen"),
            argument("--workers", type=int, choices=range(1, 62), metavar="N", default=4, help="projects at the same time"))
    command(cmd_raster_plan, project, argument("--targets", default="all-lower"), argument("-o", "--output"))
    for stream in (sys.stdout, sys.stderr):  # Windows would fail on file names in other languages.
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = parser.parse_args()
    gc.disable()  # It would search a million small objects again and again, and this process ends soon.
    sys.exit(args.run(args))


if __name__ == "__main__":
    main()
