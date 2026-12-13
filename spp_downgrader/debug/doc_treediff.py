#!/usr/bin/env python3
"""Shows where the objects of two projects differ, such as a converted one and one that Painter saved.

  python debug/doc_treediff.py REFERENCE.spp BUILT.spp [dataset]
"""
from itertools import zip_longest
from pathlib import Path
import sys

import h5py

sys.path.insert(0, str(Path(__file__).parents[1]))
from engine import hbo  # noqa: E402


def differences(wanted, built, path=""):
    if wanted is None or built is None:
        if wanted is not built:
            yield f"{path}: only in {'BUILT' if wanted is None else 'REFERENCE'}"
        return
    if wanted.type != built.type:
        yield f"{path}: {wanted.type} became {built.type}"
    for name in dict.fromkeys(field.name for field in wanted.fields + built.fields):
        one, two = wanted.field(name), built.field(name)
        if not one or not two:
            yield f"{path}/{name}: only in {'REFERENCE' if one else 'BUILT'}"
        elif one.code != two.code:
            yield f"{path}/{name}: code {one.code} became {two.code}"
        else:
            for at, pair in enumerate(zip_longest(one.objects, two.objects)):
                yield from differences(*pair, f"{path}/{name}[{at}]" if one.code in hbo.ARRAYS else f"{path}/{name}")


def main():
    if len(sys.argv) not in (3, 4):
        sys.exit(__doc__)
    dataset = sys.argv[3] if len(sys.argv) > 3 else "paint/document.bin"
    roots = []
    for path in sys.argv[1:3]:
        with h5py.File(path) as file:
            roots.append(hbo.read(file[dataset][()].tobytes())[0])
    found = list(differences(*roots))
    print(f"{len(found)} differences in {dataset}", *found, sep="\n  ")


if __name__ == "__main__":
    main()
