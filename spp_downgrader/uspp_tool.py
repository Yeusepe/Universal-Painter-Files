#!/usr/bin/env python3
"""uspp_tool - client-facing universal .uspp converter (the bundled exe the Painter
plugin calls). One CLI over the extractor + builder + profile/lossiness engine.

Subcommands:
  pack    <in.spp> -o <out.uspp>          extract + write the universal manifest
  plan    --uspp <f> --target <maj.min>   -> JSON {direction, supported, lossy, lost_features, ...}
  build   --uspp <f> --target <maj.min> -o <out.spp>   produce a native .spp for the target
  convert <in.spp> --target <maj.min> -o <out.spp>     one-shot pack + build (.spp -> .spp)
  info    --uspp <f>                      print the manifest

Direction (S = .uspp created version, T = target/running version):
  T == S            exact          rebuild at S, no transform
  T  > S            native_upgrade rebuild at S, Painter upgrades on open
  T  < S            downgrade      execute profile chain v{S}_to_v{T} (lossy)
"""
import os
import sys
import json
import zipfile
import argparse
import contextlib
import struct

TOOL_VERSION = "1.0.0"
FORMAT_VERSION = 2

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "spp_extractor"))
sys.path.insert(0, os.path.join(_HERE, "spp_builder"))

# When frozen by PyInstaller, point the engine at the bundled profiles dir.
if getattr(sys, "frozen", False):
    os.environ.setdefault("SPP_PROFILE_DIR", os.path.join(sys._MEIPASS, "profiles"))


# --------------------------------------------------------------- version helpers

def parse_ver(s):
    """'12.1' / '12' / '12.1.0' -> (major, minor)."""
    parts = [int(x) for x in str(s).split(".") if x != ""]
    return (parts[0], parts[1] if len(parts) > 1 else 0)


def ver_label(major, minor):
    """(8,1)->'8.1'  (9,0)->'9'  -- matches profile file naming."""
    return f"{major}.{minor}" if minor else str(major)


def _vkey(label):
    return tuple(int(x) for x in label.split("."))


# ---------------------------------------------------------------------- manifest

def load_manifest(uspp_path):
    with zipfile.ZipFile(uspp_path) as z:
        manifest = json.loads(z.read("manifest.json"))
        try:
            meta = json.loads(z.read("metadata.json"))
        except KeyError:
            meta = {}
    return manifest, meta


def has_sdk_edits(manifest):
    """SDK edits live beside the Painter data, which is all this tool converts."""
    return manifest.get("authored_document") is not None


SDK_EDITS_ERROR = "this .uspp has SDK edits, which cannot be written into a .spp yet"


def load_raster_manifest(uspp_path):
    with zipfile.ZipFile(uspp_path) as z:
        from lib.raster_manifest import load_from_zip
        return load_from_zip(z)


def created_version_of(manifest, meta):
    """(major, minor) the .uspp was authored in. Prefer manifest.created_version,
    fall back to metadata.painter_version (older .uspp without the universal manifest)."""
    cv = manifest.get("created_version") or meta.get("painter_version") or {}
    if cv.get("major") is not None:
        return (int(cv["major"]), int(cv.get("minor") or 0))
    return None


def source_revision_of(manifest, meta):
    """Keep the saved patch for display while profiles use major/minor boundaries."""
    version = created_version_of(manifest, meta)
    if version is None:
        return None
    label = ver_label(*version)
    for info in (manifest.get('created_version'), meta.get('painter_version')):
        if not info or info.get('patch') is None:
            continue
        if created_version_of({}, {'painter_version': info}) == version:
            return f"{version[0]}.{version[1]}.{int(info['patch'])}"
    return label


# --------------------------------------------------------- profile graph helpers

def _edges():
    from lib import migration_profile as mp
    pdir = os.environ.get("SPP_PROFILE_DIR", mp._DEFAULT_PROFILE_DIR)
    return mp._discover_edges(pdir)


def compute_supported_versions(created_label):
    """created version + every label reachable downward through adjacent steps."""
    from lib import migration_profile as mp
    created_label = ver_label(*parse_ver(created_label))
    edges = _edges()
    start = mp._snap_source(created_label, edges)
    seen = {created_label, start}
    stack = [start]
    while stack:
        cur = stack.pop()
        for nxt in edges.get(cur, {}):
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return sorted(seen, key=_vkey, reverse=True)


def resolve_direction(s_label, t_label):
    """-> (direction, supported)."""
    s_label, t_label = (ver_label(*parse_ver(v)) for v in (s_label, t_label))
    sk, tk = _vkey(s_label), _vkey(t_label)
    if tk == sk:
        return "exact", True
    if tk > sk:
        return "native_upgrade", True
    from lib import migration_profile as mp
    edges = _edges()
    snapped_from = mp._snap_source(s_label, edges)
    snapped = mp._snap_target(t_label, edges)
    path = mp._find_path(edges, snapped_from, snapped)
    if path is None and sk[0] == tk[0]:
        return "downgrade", mp._major_baseline_profile(sk[0]) is not None
    return "downgrade", path is not None


def _reload_profile_engine():
    import importlib
    for name in ("lib.migration_profile", "lib.hbo_reserializer"):
        if name in sys.modules:
            importlib.reload(sys.modules[name])
    from lib import hbo_reserializer as hr
    return hr


def _bind_raster_target(s_label, t_label):
    os.environ["SPP_PROFILE"] = f"v{s_label}_to_v{t_label}"
    os.environ["SPP_TARGET_VERSION"] = t_label
    return _reload_profile_engine()


def _hbo_raster_requests(raw, dataset_path, s_label, t_label):
    if dataset_path not in ("paint/document.bin", "paint/default_material.bin"):
        return []
    if len(raw) < 12 or struct.unpack("<I", raw[:4])[0] != 0x1B7C2FDD:
        return []
    hr = _bind_raster_target(s_label, t_label)
    return hr.HBOSerializer(raw).raster_plan(dataset_path=dataset_path, target_label=t_label)


def _migration_requirements_from_uspp(uspp_path, s_label, t_label, profile):
    from lib.lossiness import cardinality_loss_report, projection_loss_report, unknown_type_report
    requests, losses, errors = [], [], []
    needs_losses = any("object" in step.field_rekind.values() or step.schema for step in profile.steps)
    hr = None
    with zipfile.ZipFile(uspp_path) as z:
        datasets = json.loads(z.read("datasets.json"))
        for path, info in datasets.items():
            raster_scope = path in ("paint/document.bin", "paint/default_material.bin")
            if not raster_scope and not needs_losses:
                continue
            data_file = info.get("data_file") or 'data/' + path.replace('/', '_').replace('\\', '_') + '.bin'
            if not info.get("is_hbo"):
                with z.open(data_file) as probe:
                    if probe.read(4) != struct.pack("<I", 0x1B7C2FDD):
                        continue
            raw = z.read(data_file)
            if len(raw) < 12 or struct.unpack('<I', raw[:4])[0] != 0x1B7C2FDD:
                continue
            if hr is None:
                hr = _bind_raster_target(s_label, t_label)
            serializer = hr.HBOSerializer(raw)
            if raster_scope:
                requests.extend(serializer.raster_plan(dataset_path=path, target_label=t_label))
            if needs_losses:
                try:
                    with contextlib.redirect_stdout(sys.stderr):
                        cardinality, projection = serializer.analyze_migration_losses(dataset_path=path)
                    losses.extend(cardinality_loss_report(cardinality, path))
                    losses.extend(projection_loss_report(projection, path))
                    losses.extend(unknown_type_report(serializer.unknown_types, path))
                except ValueError as exc:
                    errors.append(dict(dataset=path, message=str(exc)))
    return requests, losses, errors


def _read_native_version_and_hbo(spp_path):
    import h5py
    from spp_extractor import _parse_project_settings, _painter_version
    version = None
    items = []
    with h5py.File(spp_path, "r") as f:
        if "projectsettings.ini" in f:
            try:
                settings = bytes(f["projectsettings.ini"][()])
                parsed = _painter_version(_parse_project_settings(settings))
                if parsed:
                    version = ver_label(parsed['major'], parsed['minor'])
            except Exception:
                pass

        def visit(name, obj):
            try:
                import h5py as _h5py
                if not isinstance(obj, _h5py.Dataset):
                    return
                raw = bytes(obj[()])
                if len(raw) >= 12 and struct.unpack("<I", raw[:4])[0] == 0x1B7C2FDD:
                    items.append((name, raw))
            except Exception:
                pass

        f.visititems(visit)
    return version, items


def _targets_for_raster_plan(source_label, targets_arg):
    if targets_arg == "all-lower":
        return [v for v in compute_supported_versions(source_label)
                if _vkey(v) < _vkey(source_label)]
    return [ver_label(*parse_ver(v.strip())) for v in str(targets_arg).split(",") if v.strip()]


# ------------------------------------------------------------------- subcommands

def cmd_pack(args):
    from spp_extractor import SPPExtractor, emit_progress
    emit_progress(-1, "Reading project…")
    ex = SPPExtractor(args.input, verbose=args.verbose)
    with ex.extract(decode_hbo=False) as extraction:
        emit_progress(0.10, "Compressing project…")
        cv = extraction.metadata.get("painter_version") or {}
        created = dict(cv) if cv.get("major") is not None else None
        extra = {
            "format_version": FORMAT_VERSION,
            "tool_version": TOOL_VERSION,
            "created_version": created,
            "supports_native_upgrade": True,
        }
        if created:
            extra["supported_versions"] = compute_supported_versions(ver_label(created["major"], created["minor"]))
            print(f"Detected Painter v{source_revision_of(extra, extraction.metadata)}")
        ex.save_as_uspp(
            extraction,
            args.output,
            extra_manifest=extra,
            raster_capture_dir=getattr(args, "raster_capture_dir", None),
            raster_budget_bytes=(
                int(args.raster_budget_mb) * 1024 * 1024
                if getattr(args, "raster_budget_mb", None) is not None else None
            ),
        )
    print(f"packed -> {args.output}")
    return 0


def cmd_convert(args):
    """One-shot .spp -> .spp: pack to an intermediate .uspp, then build for the target."""
    import tempfile
    from lib.output import check_source_destination

    check_source_destination(args.input, args.output)

    keep = getattr(args, "keep_uspp", None)
    if keep:
        uspp_path = keep
        tmp = None
    else:
        tmp = tempfile.NamedTemporaryFile(suffix=".uspp", delete=False)
        tmp.close()
        uspp_path = tmp.name

    try:
        pack_ns = argparse.Namespace(
            input=args.input,
            output=uspp_path,
            raster_capture_dir=getattr(args, "raster_capture_dir", None),
            raster_budget_mb=getattr(args, "raster_budget_mb", None),
            verbose=args.verbose,
        )
        rc = cmd_pack(pack_ns)
        if rc != 0:
            return rc

        build_ns = argparse.Namespace(
            uspp=uspp_path,
            target=args.target,
            output=args.output,
            verbose=args.verbose,
        )
        return cmd_build(build_ns)
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass


def cmd_info(args):
    manifest, meta = load_manifest(args.uspp)
    cv = created_version_of(manifest, meta)
    print(json.dumps({
        "created_version": ver_label(*cv) if cv else None,
        "source_revision": source_revision_of(manifest, meta),
        "supported_versions": manifest.get("supported_versions"),
        "format_version": manifest.get("format_version"),
        "tool_version": manifest.get("tool_version"),
        "source_file": manifest.get("source_file"),
    }, indent=2))
    return 0


def cmd_plan(args):
    manifest, meta = load_manifest(args.uspp)
    if has_sdk_edits(manifest):
        print(json.dumps({"error": SDK_EDITS_ERROR}))
        return 2
    cv = created_version_of(manifest, meta)
    if not cv:
        print(json.dumps({"error": "no created_version in .uspp"}))
        return 2
    s_label = ver_label(*cv)
    t_label = ver_label(*parse_ver(args.target))
    direction, supported = resolve_direction(s_label, t_label)

    lost = []
    raster_requests = []
    raster_summary = {}
    migration_errors = []
    if direction == "downgrade" and supported:
        from lib import migration_profile as mp
        from lib.lossiness import build_lossiness_report
        from lib.raster_manifest import summarize
        profile = mp.load(f"v{s_label}_to_v{t_label}")
        lost = build_lossiness_report(profile)
        if parse_ver(t_label)[0] <= 10:
            from lib.shader_compat import OPENPBR_LOSS, uses_openpbr
            with zipfile.ZipFile(args.uspp) as zf:
                datasets = json.loads(zf.read('datasets.json'))
                for path, info in datasets.items():
                    if path.endswith('.shader') and '/.alg_meta/' not in path:
                        payload = info.get('data_file') or 'data/' + path.replace('/', '_').replace('\\', '_') + '.bin'
                        if payload in zf.namelist() and uses_openpbr(zf.read(payload)):
                            lost.append(OPENPBR_LOSS)
                            break
        raster_requests, migration_losses, migration_errors = _migration_requirements_from_uspp(args.uspp, s_label, t_label, profile)
        lost.extend(migration_losses)
        raster_summary = summarize(load_raster_manifest(args.uspp), raster_requests)

    result = {
        "direction": direction,
        "supported": supported,
        "blocked": bool(migration_errors),
        "migration_errors": migration_errors,
        "lossy": bool(lost) or bool(raster_requests),
        "lost_features": lost,
        "raster_requests": raster_requests,
        "source_version": s_label,
        "source_revision": source_revision_of(manifest, meta),
        "target_version": t_label,
        "tool_version": TOOL_VERSION,
    }
    if raster_summary:
        result.update(raster_summary)
    else:
        result.update({
            "raster_required": False,
            "raster_available": False,
            "missing_raster_fallbacks": [],
            "editable_loss": [],
        })
    print(json.dumps(result, indent=2))
    return 0


def cmd_raster_plan(args):
    s_label, items = _read_native_version_and_hbo(args.input)
    if not s_label:
        print(json.dumps({"error": "could not detect source Painter version"}))
        return 2
    targets = _targets_for_raster_plan(s_label, args.targets)
    result = {
        "version": 1,
        "source": args.input,
        "source_version": s_label,
        "targets": targets,
        "requests": [],
        "assets": [],
        "warnings": [],
    }
    for t_label in targets:
        direction, supported = resolve_direction(s_label, t_label)
        if direction != "downgrade" or not supported:
            result["warnings"].append(f"no downgrade path from v{s_label} to v{t_label}")
            continue
        for dataset_path, raw in items:
            result["requests"].extend(_hbo_raster_requests(raw, dataset_path, s_label, t_label))
    # De-dupe identical request ids across datasets/targets after all targets are scanned.
    seen = {}
    deduped = []
    for req in result["requests"]:
        rid = req.get("id")
        previous = seen.get(rid)
        if previous is not None:
            for key in ("reason", "object_type"):
                incoming = req.get(key)
                current = previous.get(key)
                if incoming and incoming not in str(current or "").split(","):
                    previous[key] = ",".join(v for v in (current, incoming) if v)
            previous_capture = previous.setdefault("capture", {})
            incoming_capture = req.get("capture") or {}
            old_mask = previous_capture.get("channel_mask")
            new_mask = incoming_capture.get("channel_mask")
            if old_mask is None:
                previous_capture["channel_mask"] = new_mask
            elif new_mask is not None:
                previous_capture["channel_mask"] = old_mask | new_mask
            continue
        seen[rid] = req
        deduped.append(req)
    result["requests"] = deduped
    text = json.dumps(result, indent=2)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(text)
    else:
        print(text)
    return 0


def cmd_build(args):
    manifest, meta = load_manifest(args.uspp)
    if has_sdk_edits(manifest):
        print(f"error: {SDK_EDITS_ERROR}", file=sys.stderr)
        return 2
    cv = created_version_of(manifest, meta)
    if not cv:
        print("error: no created_version in .uspp", file=sys.stderr)
        return 2
    s_label = ver_label(*cv)
    t_major, t_minor = parse_ver(args.target)
    t_label = ver_label(t_major, t_minor)
    direction, supported = resolve_direction(s_label, t_label)
    if not supported:
        print(f"error: no conversion path from v{s_label} to v{t_label}", file=sys.stderr)
        return 3

    if direction == "downgrade":
        from lib import migration_profile as mp
        snapped = mp._snap_target(t_label, _edges())
        if snapped != t_label:
            print(f"v{t_label} requested -> building for v{snapped} (shares the v{snapped.split('.')[0]}.x format; opens in v{t_label} and newer)")
        os.environ["SPP_PROFILE"] = f"v{s_label}_to_v{t_label}"
        # Raster requirements use the requested target, including its minor revision.
        os.environ["SPP_TARGET_VERSION"] = t_label
        build_spp = _import_builder()
        ok = build_spp(args.uspp, args.output, verbose=args.verbose, target_major=t_major)
    else:
        # Exact / native-upgrade builds copy compatible streams as-is. Painter upgrades
        # on open if needed; do not infer the source major as a downgrade target.
        os.environ.pop("SPP_PROFILE", None)
        build_spp = _import_builder()
        ok = build_spp(
            args.uspp,
            args.output,
            verbose=args.verbose,
            target_major=None,
            preserve_source=True,
        )

    if ok:
        print(f"built -> {args.output}")
        return 0
    print("error: build failed", file=sys.stderr)
    return 1


def _import_builder():
    """Import the builder AFTER SPP_PROFILE is set so the import-time profile binding
    is correct. Reload the profile/engine chain if already imported (in-process reuse)."""
    import importlib
    for name in ("lib.migration_profile", "lib.hbo_reserializer", "spp_builder"):
        if name in sys.modules:
            importlib.reload(sys.modules[name])
    from spp_builder import build_spp
    return build_spp


def main():
    ap = argparse.ArgumentParser(description="Universal .uspp converter")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("pack"); p.add_argument("input"); p.add_argument("-o", "--output", required=True); p.add_argument("--raster-capture-dir"); p.add_argument("--raster-budget-mb", type=int); p.set_defaults(fn=cmd_pack)
    p = sub.add_parser("raster-plan"); p.add_argument("input"); p.add_argument("--targets", default="all-lower"); p.add_argument("-o", "--output"); p.set_defaults(fn=cmd_raster_plan)
    p = sub.add_parser("plan"); p.add_argument("--uspp", required=True); p.add_argument("--target", required=True); p.set_defaults(fn=cmd_plan)
    p = sub.add_parser("build"); p.add_argument("--uspp", required=True); p.add_argument("--target", required=True); p.add_argument("-o", "--output", required=True); p.set_defaults(fn=cmd_build)
    p = sub.add_parser("convert"); p.add_argument("input"); p.add_argument("--target", required=True); p.add_argument("-o", "--output", required=True); p.add_argument("--raster-capture-dir"); p.add_argument("--raster-budget-mb", type=int); p.add_argument("--keep-uspp"); p.set_defaults(fn=cmd_convert)
    p = sub.add_parser("info"); p.add_argument("--uspp", required=True); p.set_defaults(fn=cmd_info)

    args = ap.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
