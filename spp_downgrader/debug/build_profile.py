#!/usr/bin/env python3
"""Generate a migration-profile skeleton for a new version step.

The recurring manual labor in adding a downgrade step is rediscovering the
target version's object schema (which members each type has, in what order) and
its per-dataset data_version numbers. Both are mechanical and live in real files,
so this derives them automatically from one or more target-version `.spp`
files and writes:

  spp_extractor/lib/v<to>_schema.json      target type -> [ordered members]
  profiles/v<from>_to_v<to>.json           profile skeleton wired to that schema

What it CANNOT infer (needs compatibility-testing judgment, left as TODO in the file):
  - type_rename / baking_*_rename  (a type or id was renamed, fields identical)
  - blacklist                      (top-level dict types the target rejects by name;
                                    the "Invalid dict type : X" error names them)
  - baking_schema                  (reuse v10's or extract from a native corpus)

Only inline-format targets (v10 and, presumably, older) are supported -- that is
the format this parser reads. The source format's binary codec is separate code.

Usage:
  python debug/build_profile.py --from 11 --to 10 native_v10_a.spp native_v10_b.spp
"""
import h5py, struct, sys, json, os, glob, collections, argparse

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "spp_extractor"))
from lib.hbo_reserializer import HBOSerializer
from automap import _canonical_order as canonical_order

MAGIC = 0x1B7C2FDD
members = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
order_samples = collections.defaultdict(list)


def parse(data):
    root = HBOSerializer(data).parse_root_object()
    observed = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    orders = collections.defaultdict(list)
    pending = [root]
    while pending:
        name, fields = pending.pop()
        if fields is None:
            continue
        orders[name].append(tuple(field[0] for field in fields))
        for field, code, value in fields:
            observed[name][field][code] += 1
            if value[0] == "object":
                pending.append(value[1])
            elif value[0] == "array":
                pending.extend(item[1] for item in value[1][1] if item[0] == "object")
    # Merge only a completely parsed and collected sample.
    for name, samples in orders.items():
        target = members[name]
        for field, counts in observed[name].items():
            target[field].update(counts)
        order_samples[name].extend(samples)


def process(path, version_map):
    try:
        f = h5py.File(path, 'r')
    except Exception:
        return 0
    n = 0
    def vi(name, o):
        nonlocal n
        if not isinstance(o, h5py.Dataset):
            return
        try:
            raw = bytes(o[()])
        except Exception:
            return
        if len(raw) >= 16 and struct.unpack('<I', raw[:4])[0] == MAGIC and struct.unpack('<I', raw[4:8])[0] == 0:
            dv = struct.unpack('<I', raw[8:12])[0]
            try:
                parse(raw)
                version_map.setdefault(name, dv)  # first successful native file wins
                n += 1
            except Exception:
                pass
    f.visititems(vi); f.close(); return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--from', dest='vfrom', type=int, required=True)
    ap.add_argument('--to', dest='vto', type=int, required=True)
    ap.add_argument('files', nargs='+', help='native target (lower-version) .spp files or globs')
    a = ap.parse_args()

    files = []
    for pat in a.files:
        files += glob.glob(pat)
    files = sorted(set(files))
    if not files:
        sys.exit("no input files matched")

    version_map = {}
    total = 0
    for f in files:
        c = process(f, version_map)
        total += c
        print(f"  parsed {c} v{a.vto} streams from {f}", file=sys.stderr)

    schema = {t: canonical_order(order_samples[t]) for t in sorted(members)}
    here = os.path.dirname(__file__)
    lib = os.path.normpath(os.path.join(here, '..', 'spp_extractor', 'lib'))
    profdir = os.path.normpath(os.path.join(here, '..', 'profiles'))
    os.makedirs(profdir, exist_ok=True)

    schema_name = f"v{a.vto}_schema.json"
    json.dump(schema, open(os.path.join(lib, schema_name), 'w'), indent=1)

    max_dv = max(version_map.values()) if version_map else 0
    profile = {
        "from": a.vfrom, "to": a.vto,
        "_comment": "AUTO-GENERATED SKELETON. schema + data_version_map derived from target-version files; fill the TODO maps from compatibility testing.",
        "source_format": "registry" if a.vfrom >= 11 else "inline",
        "target_format": "inline",
        "target_max_data_version": max_dv,
        "data_version_map": dict(sorted(version_map.items())),
        "dataset_renames": {},
        "blacklist": ["TODO: top-level dict types the target rejects by name (see 'Invalid dict type : X')"],
        "type_rename": {},
        "baking_tweak_rename": {},
        "baking_baker_id_rename": {},
        "schema_file": schema_name,
        "baking_schema_file": "TODO: reuse v10_baking_schema.json or extract from a native corpus",
    }
    prof_path = os.path.join(profdir, f"v{a.vfrom}_to_v{a.vto}.json")
    json.dump(profile, open(prof_path, 'w'), indent=2)

    print(f"\n=== {len(schema)} types / {total} streams / {len(version_map)} datasets ===", file=sys.stderr)
    print(f"wrote {os.path.join(lib, schema_name)}", file=sys.stderr)
    print(f"wrote {prof_path}", file=sys.stderr)
    print("Next: fill TODO renames/blacklist/baking_schema, then SPP_PROFILE=v%d_to_v%d" % (a.vfrom, a.vto), file=sys.stderr)


if __name__ == "__main__":
    main()
