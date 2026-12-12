"""Command line: results on stdout, errors on stderr."""
import argparse
from dataclasses import asdict
import json
import sys
from . import Archive, Converter, Project, USPPError, __version__
from ._io import plain


def _tree(value):
    """Decoded values as JSON; bytes with no exact text or number form become hex."""
    if isinstance(value, dict):
        return {k: _tree(v) for k, v in value.items() if k != "raw" or value["value_type"] == "uninterpreted"}
    if isinstance(value, (list, tuple)):
        return [_tree(v) for v in value]
    return {"hex": value.hex()} if isinstance(value, bytes) else value


def inspect(args):
    with Archive.open(args.input) as archive:
        manifest = plain(archive.manifest)
        if manifest.get("source_file"):
            manifest["source_file"] = "<redacted>"
        result = dict(manifest=manifest, validation=archive.validate().to_dict(), members=[asdict(m) for m in archive.members])
        if archive.supported:
            datasets = archive.datasets
            for path in args.dataset or ():
                archive.open_dataset(path).close()
            result["datasets"] = [dict(path=d.path, data_file=d.data_file, size=d.size) for d in datasets.values()]
            if args.decode:
                from .codecs.hbo import decode_hbo, is_hbo
                result["decoded"] = {}
                for path in args.dataset or datasets:
                    raw = archive.read_dataset(path)
                    if is_hbo(raw):
                        try:
                            result["decoded"][path] = _tree(decode_hbo(raw, limits=archive.limits).tree)
                        except USPPError as error:
                            result["decoded"][path] = dict(error=error.diagnostic.to_dict())
        return result


def validate(args):
    with Archive.open(args.input) as archive:
        report = archive.validate(verify_payloads=not args.quick, verify_hashes=not args.quick).to_dict()
    return report, 0 if report["status"] == "valid" else 1


def extract(args):
    if args.asset:
        with Project.open(args.input) as project:
            path = project.asset(args.asset).export(args.output, format=args.format, alpha_mode=args.alpha)
            return dict(output=str(path))
    with Archive.open(args.input) as archive:
        if args.rasters:
            return archive.extract_rasters(args.output)
        return dict(output=str(archive.extract(args.output, args.member)))


def assets(args):
    with Project.open(args.input) as project:
        return dict(assets=[dict(id=a.id, kind=a.kind, size=a.info.size) for a in project.assets],
                    references=[asdict(r) for r in project.resource_references()],
                    diagnostics=[d.to_dict() for d in project.diagnostics])


def pack(args):
    return dict(output=str(Converter(args.tool).pack(args.input, args.output)))


def plan(args):
    result = Converter(args.tool).plan(args.input, args.target)
    return asdict(result), 1 if result.blocked else 0


def convert(args):
    result = Converter(args.tool).convert(args.input, args.output, args.target, allow_lossy=args.allow_lossy)
    return asdict(result) | dict(output=args.output)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="uspp", description="Inspect, extract and convert Universal SPP projects")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    def command(function, help, *, output=False, tool=False, target=False):
        sub = commands.add_parser(function.__name__, help=help)
        sub.add_argument("input")
        sub.set_defaults(function=function)
        if output:
            sub.add_argument("-o", "--output", required=True)
        if tool:
            sub.add_argument("--tool", required=True, help="Path to uspp_tool.exe or uspp_tool.py")
        if target:
            sub.add_argument("--target", required=True, help="Painter version, e.g. 10.1")
        return sub

    sub = command(inspect, "Show what a .uspp contains")
    sub.add_argument("--decode", action="store_true", help="Include decoded Painter objects")
    sub.add_argument("--dataset", action="append", help="Decode only this dataset (repeatable)")
    command(validate, "Check a .uspp, including checksums").add_argument("--quick", action="store_true", help="Check structure only")
    sub = command(extract, "Extract raw members, captured rasters or one asset", output=True)
    choice = sub.add_mutually_exclusive_group()
    choice.add_argument("--member", action="append", help="Extract only this member (repeatable)")
    choice.add_argument("--rasters", action="store_true")
    choice.add_argument("--asset", help="Dataset path or resource URL")
    sub.add_argument("--format", choices=("raw", "png", "pixels"), default="raw")
    sub.add_argument("--alpha", choices=("opaque", "straight"), help="How to treat alpha in a PNG")
    command(assets, "List stored assets and the resources the project refers to")
    command(pack, "Turn a .spp into a .uspp", output=True, tool=True)
    command(plan, "Show what a conversion would lose", tool=True, target=True)
    command(convert, "Convert to a .spp for another version", output=True, tool=True, target=True).add_argument(
        "--allow-lossy", action="store_true")

    args = parser.parse_args(argv)
    try:
        result = args.function(args)
    except USPPError as error:
        json.dump(error.diagnostic.to_dict(), sys.stderr)
        print(file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError) as error:
        print(f"uspp: {error}", file=sys.stderr)
        return 2
    result, code = result if isinstance(result, tuple) else (result, 0)
    json.dump(result, sys.stdout, indent=2)
    print()
    return code


if __name__ == "__main__":
    sys.exit(main())
