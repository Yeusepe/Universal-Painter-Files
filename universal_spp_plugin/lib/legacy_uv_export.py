"""Expand numbered UV-tile files actually emitted by the host exporter."""
import json
import os
import re


def expand_manifest_uv_tiles(manifest_path):
    """Replace a requested ``name.png`` asset with emitted ``name.1001.png`` tiles."""
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    base = os.path.dirname(os.path.abspath(manifest_path))
    expanded = []
    tile_count = 0
    for asset in manifest.get("assets") or []:
        relative = asset.get("path") or asset.get("file")
        if not relative:
            expanded.append(asset)
            continue
        absolute = relative if os.path.isabs(relative) else os.path.join(base, relative)
        folder = os.path.dirname(absolute)
        filename = os.path.basename(absolute)
        stem, extension = os.path.splitext(filename)
        pattern = re.compile(
            r"^" + re.escape(stem) + r"\.(1\d{3})" + re.escape(extension) + r"$",
            re.IGNORECASE,
        )
        matches = []
        if os.path.isdir(folder):
            for candidate in os.listdir(folder):
                match = pattern.match(candidate)
                if match:
                    matches.append((int(match.group(1)), candidate))
        if not matches:
            expanded.append(asset)
            continue
        for uv_tile, candidate in sorted(matches):
            item = dict(asset)
            item.pop("file", None)
            item["path"] = os.path.relpath(os.path.join(folder, candidate), base)
            item["uv_tile"] = uv_tile
            expanded.append(item)
            tile_count += 1
    manifest["assets"] = expanded
    with open(manifest_path, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
    return tile_count
