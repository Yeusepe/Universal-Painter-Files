"""Helpers for raster fallback metadata inside .uspp archives."""
import hashlib
import json
import os
from pathlib import Path


MANIFEST_NAME = "raster/manifest.json"
ASSET_PREFIX = "raster/assets/"
VERSION = 1
DEFAULT_BUDGET_BYTES = 512 * 1024 * 1024


def empty_manifest():
    return {
        "version": VERSION,
        "requests": [],
        "skipped_requests": [],
        "assets": [],
        "warnings": [],
    }


def load_from_zip(zf):
    try:
        return json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
    except KeyError:
        return empty_manifest()
    except Exception as e:
        m = empty_manifest()
        m["warnings"].append(f"could not read raster manifest: {e}")
        return m


def asset_request_ids(manifest):
    out = set()
    for asset in manifest.get("assets") or []:
        rid = asset.get("request_id")
        if rid:
            out.add(rid)
    return out


def summarize(manifest, requests=None):
    if requests is None:
        requests = manifest.get("requests") or []
    skipped = {r.get("request_id") for r in manifest.get("skipped_requests") or []
               if r.get("reason") == "unused_texture_set"}
    requests = [r for r in requests if r.get("id") not in skipped]
    have = asset_request_ids(manifest)
    missing = [r for r in requests if r.get("id") not in have]
    return {
        "raster_required": bool(requests),
        "raster_request_count": len(requests),
        "raster_available": bool(requests) and not missing,
        "missing_raster_fallbacks": missing,
        "editable_loss": sorted({r.get("scope") for r in requests if r.get("scope") in ("group", "full_stack_channel")}),
        "raster_asset_count": len(manifest.get("assets") or []),
        "raster_warnings": list(manifest.get("warnings") or []),
    }


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_capture_manifest(capture_dir):
    base = Path(capture_dir)
    for rel in ("raster/manifest.json", "manifest.json"):
        p = base / rel
        if p.exists():
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f), p.parent
    return None, base


def add_capture_dir_to_zip(zf, capture_dir, budget_bytes=DEFAULT_BUDGET_BYTES):
    """Store a capture directory into `zf` as raster/manifest.json + assets.

    Capture manifests may list:
      requests: plan requests emitted by uspp_tool raster-plan
      assets: {request_id, path, kind?, mime?}
    Asset paths are relative to the capture manifest directory unless absolute.
    """
    out = empty_manifest()
    if not capture_dir:
        zf.writestr(MANIFEST_NAME, json.dumps(out, indent=2))
        return out
    cap, cap_base = _load_capture_manifest(capture_dir)
    if cap is None:
        raise ValueError("Raster capture directory has no manifest.json")
    if cap.get("warnings"):
        raise ValueError("Raster capture reported failures: " + "; ".join(cap["warnings"]))
    out["requests"] = list(cap.get("requests") or [])
    out["skipped_requests"] = list(cap.get("skipped_requests") or [])
    stored = {}
    total = 0
    for asset in cap.get("assets") or []:
        rel = asset.get("path") or asset.get("file")
        if not rel:
            raise ValueError(f"Raster asset for {asset.get('request_id')} has no path")
        p = Path(rel)
        if not p.is_absolute():
            p = cap_base / p
        sha = _sha256_file(p)
        size = os.path.getsize(p)
        if sha not in stored and total + size > budget_bytes:
            raise ValueError(f"Raster budget exceeded by {p.name}; required capture was not packed")
        ext = p.suffix.lower() or ".png"
        arc = stored.get(sha)
        if arc is None:
            arc = f"{ASSET_PREFIX}{sha}{ext}"
            zf.write(str(p), arc)
            stored[sha] = arc
            total += size
        item = dict(asset)
        item.update({
            "sha256": sha,
            "size": size,
            "archive_path": arc,
            "mime": asset.get("mime") or ("image/png" if ext == ".png" else "application/octet-stream"),
        })
        item.pop("path", None)
        item.pop("file", None)
        out["assets"].append(item)
    missing = summarize(out)["missing_raster_fallbacks"]
    if missing:
        raise ValueError(f"Required raster captures were not packed: {', '.join(str(r.get('id')) for r in missing)}")
    zf.writestr(MANIFEST_NAME, json.dumps(out, indent=2))
    return out
