#!/usr/bin/env python3
"""Extract a v10 HBO schema (type -> ordered members) from a corpus of native
v10 .spp files, programmatically.

v10 tagged HBO encodes every object inline as: type name + (member name, value)*.
By walking many real v10 files we collect, per object type, the set/order of
members and the value-kind/type-code each member uses. This becomes the schema
the downgrader projects v11 objects onto (drop members v10 doesn't have, reorder
to v10 order) -- generic for any file.

Usage: python debug/extract_v10_schema.py "path/to/reference-projects/*.spp"
Writes v10_schema.json beside this script. Input files or globs are required.
"""
import argparse
import sys, glob, json, os

from build_profile import members, order_samples, parse, canonical_order
from build_profile import process as _process


def process(path):
    return _process(path, {})

if __name__=="__main__":
    ap = argparse.ArgumentParser(description="Extract a v10 HBO schema from native reference files.")
    ap.add_argument("inputs", nargs="+", help="native v10 .spp files or glob patterns")
    pats = ap.parse_args().inputs
    files=[]
    for p in pats: files+=glob.glob(p)
    files=sorted(set(files))
    if not files:
        ap.error("no reference files matched the supplied inputs")
    total=0
    for f in files:
        c=process(f); total+=c
        print(f"  parsed {c} v10 streams from {f}", file=sys.stderr)
    schema={}
    for t,mem in members.items():
        order=canonical_order(order_samples[t])
        schema[t]={m:{"codes":dict(mem[m]),"common_code":mem[m].most_common(1)[0][0]} for m in order}
    print(f"\n=== {len(schema)} v10 types from {len(files)} files / {total} streams ===", file=sys.stderr)
    for t in sorted(schema)[:60]:
        print(f"  {t}: {list(schema[t])}", file=sys.stderr)
    out=os.path.join(os.path.dirname(__file__),"v10_schema.json")
    json.dump(schema, open(out,"w"), indent=1)
    print(f"\nwrote {out}", file=sys.stderr)
