#!/usr/bin/env python3
"""Works out how to convert between two Painter versions from one project that was saved in both.

  python debug/automap.py NEWER.spp OLDER.spp        write the profile and schema for this step
  python debug/automap.py --corpus FOLDER            do that for every pair of neighbouring versions
  python debug/automap.py --corpus FOLDER --verify   convert each project, compare with the real older one

Changes that the files prove go straight into the profile. The others are asked once, and the answers
are kept in profiles/decisions/. With --non-interactive they are only listed.
"""
import argparse
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
import re
import sys

import h5py

sys.path.insert(0, str(Path(__file__).parents[1]))
from engine import hbo, settings  # noqa: E402
from engine.migrate import Migration  # noqa: E402
from engine.profile import DATA, load, version_key, version_label  # noqa: E402

RULES = ("type_rename", "field_rename", "field_retype", "field_rekind", "field_value_transform",
         "baking_tweak_rename", "baking_baker_id_rename")


# Reading projects

def streams(path):
    """The object streams of a project, by dataset name."""
    found = {}

    def visit(name, item):
        if isinstance(item, h5py.Dataset) and item.shape and hbo.is_hbo(item[:4].tobytes()):
            found[name] = item[()].tobytes()
    with h5py.File(path) as file:
        file.visititems(visit)
    return found


def saved_version(path):
    """The version that saved a project. Its file name only counts when the project does not say."""
    try:
        with h5py.File(path) as file:
            version = settings.read_version(file[settings.DATASET][()].tobytes()) if settings.DATASET in file else None
    except OSError:
        version = None
    if version:
        return ".".join(map(str, version.values()))
    match = re.search(r"\d+(\.\d+){0,2}", Path(path).name)
    if not match:
        raise ValueError(f"Cannot tell which version saved {path}")
    return match[0]


def references(folder):
    """The project of each version, oldest version first. The newest patch stands for its version."""
    newest = {}
    for path in sorted(Path(folder).glob("*.spp")):
        version = saved_version(path)
        label = version_label(version)
        if label not in newest or version_key(version) > version_key(newest[label][0]):
            newest[label] = version, path
    return [(label, newest[label][1]) for label in sorted(newest, key=version_key)]


# Comparing them

def field_order(samples):
    """One order that agrees with all the orders in which the fields were seen."""
    order = TopologicalSorter()
    for names in samples:
        for at, name in enumerate(names):
            order.add(name, *names[max(0, at - 1):at])
    try:
        return list(order.static_order())
    except CycleError:
        raise ValueError(f"The fields {', '.join(sorted(set().union(*samples)))} were seen in contradicting orders") from None


def schema_of(roots):
    samples = defaultdict(dict)
    for root in roots:
        for obj in hbo.walk(root):
            samples[obj.type][tuple(field.name for field in obj.fields)] = True
    return {type: field_order(orders) for type, orders in sorted(samples.items())}


def _shape(code, value):
    """A value that can be compared, starting with what kind it is."""
    if value is None or isinstance(value, hbo.Object):
        return ("object", value and (value.type, sorted((field.name, _shape(field.code, field.value)) for field in value.fields)))
    if isinstance(value, list):
        return ("array", [_shape(item.code, item.value) if isinstance(item, hbo.Field) else _shape(18, item) for item in value])
    return ("text" if code == hbo.STRING else "plain", value)


def _observe(root):
    """{type: {field: ([value], {code})}}"""
    types = {}
    for obj in hbo.walk(root):
        fields = types.setdefault(obj.type, {})
        for field in obj.fields:
            values, codes = fields.setdefault(field.name, ([], set()))
            values.append(_shape(field.code, field.value))
            codes.add(field.code)
    return types


def _pairs(old, new, found):
    """{(type, field): [(value, value)]} of the plain values at the same place in both projects."""
    for field in old.fields:
        other = new.field(field.name)
        if other and isinstance(field.value, bytes) and isinstance(other.value, bytes):
            found[old.type, field.name].append((field.number, other.number))
        elif other and (field.code in hbo.ARRAYS) == (other.code in hbo.ARRAYS):
            for one, two in zip(field.objects, other.objects):
                _pairs(one, two, found)
    return found


def compare(source, target, target_types=()):
    """Yields (rule, key, value, sure): the entries of a profile that turn source into target."""
    old, new, pairs = _observe(source), _observe(target), _pairs(source, target, defaultdict(list))
    gone, appeared = sorted(old.keys() - new.keys()), new.keys() - old.keys()
    for type in gone:
        twins = sorted(name for name in appeared if new[name].keys() == old[type].keys())
        if len(twins) == 1:
            appeared.discard(twins[0])
            yield "type_rename", type, twins[0], True
        elif twins:
            yield "type_rename", type, twins, False
        elif type not in target_types:
            yield "blacklist", type, None, True
    for type in sorted(old.keys() & new.keys()):
        unmatched = new[type].keys() - old[type].keys()
        for name in sorted(old[type].keys() - new[type].keys()):  # The schema drops these when they have no twin.
            values = old[type][name][0]
            telling = any(value[1] and (isinstance(value[1], (list, tuple)) or any(value[1])) for value in values)
            twins = [other for other in unmatched if telling and new[type][other][0] == values]
            if len(twins) == 1:
                unmatched.discard(twins[0])
                yield "field_rename", f"{type}.{name}", twins[0], False
            elif type not in target_types:
                yield "blacklist", f"{type}.{name}", None, False
        for name in sorted(old[type].keys() & new[type].keys()):
            yield from _compare_field(type, name, old[type][name], new[type][name], pairs[type, name])


def _compare_field(type, name, old, new, pairs):
    key, (old_values, old_codes), (new_values, new_codes) = f"{type}.{name}", old, new
    old_kind, new_kind = old_values[0][0], new_values[0][0]
    if old_kind == new_kind == "plain" and len(old_codes) == len(new_codes) == 1 and old_codes != new_codes:
        code = next(iter(new_codes))
        if pairs and all(before < 64 and after == 1 << before for before, after in pairs):
            yield "field_value_transform", key, {"op": "channel_enum_to_legacy_bitmask", "code": code}, True
        else:
            yield "field_retype", key, code, bool(pairs) and all(before == after for before, after in pairs)
    elif {old_kind, new_kind} == {"object", "array"}:
        yield "field_rekind", key, new_kind, True
    elif old_kind == new_kind == "text" and name in ("bakerId", "identifier") and len(old_values) == len(new_values):
        gone = {value for _, value in old_values} - {value for _, value in new_values}
        came = {value for _, value in new_values} - {value for _, value in old_values}
        renames = {(before.decode(), after.decode()) for (_, before), (_, after) in zip(old_values, new_values)
                   if before in gone and after in came}
        if renames and len(dict(renames)) == len(renames):
            rule = "baking_baker_id_rename" if name == "bakerId" else "baking_tweak_rename"
            yield rule, None, dict(sorted(renames)), False


# Writing a profile

def enter(profile, rule, key, value):
    if rule == "blacklist":
        profile[rule] = sorted({*profile[rule], key})
    elif key is None:
        profile[rule] |= value
    else:
        profile[rule][key] = value


def decide(proposal, decisions, ask):
    """The entry to make, None for no entry, or the proposal's text when nobody decided."""
    rule, key, value, sure = proposal
    text = f"{rule} {key or ''} -> {json.dumps(value, sort_keys=True)}"
    if text not in decisions:
        if sure:
            return rule, key, value
        if not ask:
            return text
        print(f"\n  {text}")
        answer = input("  [a]ccept, [d]rop it, [s]kip, or the name to use: ").strip()
        if answer in ("", "s"):
            decisions[text] = None
        elif answer == "a":
            decisions[text] = [rule, key, value]
        elif answer == "d":
            decisions[text] = ["blacklist", key, None]
        else:
            decisions[text] = ["field_rename" if "." in (key or "") else "type_rename", key, answer]
    return decisions[text]


def map_pair(newer, older, folder, *, ask):
    """Write the profile, schema and decisions for one step. Returns what is still open."""
    source, target = version_label(saved_version(newer)), version_label(saved_version(older))
    if version_key(source) <= version_key(target):
        raise ValueError(f"{newer} must come from a newer version than {older}. Patch releases share a profile.")
    raw, wanted = streams(newer), {}
    for name, data in streams(older).items():
        try:
            wanted[name] = hbo.read(data)
        except ValueError as problem:
            raise ValueError(f"The stream {name} of {older} must be readable, or its types would count as gone: {problem}") from None
    schema = schema_of(root for root, _, _ in wanted.values())
    renames = {}
    for name in raw.keys() - wanted.keys():
        if (plain := re.sub(r"\d+(?=\.\w+$)", "", name)) in wanted.keys() - raw.keys():
            renames[name] = plain
    profile = {
        "from": source, "to": target,
        "_comment": f"Mapped by automap.py from {Path(newer).name} and {Path(older).name}. "
                    f"Put changes in v{source}_to_v{target}.overrides.json.",
        "target_format": "registry" if any(registry for _, registry, _ in wanted.values()) else "inline",
        "target_max_data_version": max((version for _, _, version in wanted.values()), default=0),
        "data_version_map": {name: version for name, (_, _, version) in sorted(wanted.items())},
        "dataset_renames": renames, "blacklist": [], **{rule: {} for rule in RULES},
        "schema_file": f"v{target}_schema.json",
    }
    path = Path(folder, "decisions", f"v{source}_to_v{target}.json")
    decisions, still_open = json.loads(path.read_text("utf-8")) if path.exists() else {}, []
    for name in sorted(raw.keys() & wanted.keys()):
        try:
            root = hbo.read(raw[name])[0]
        except ValueError as problem:
            still_open.append(f"cannot read {name}: {problem}")
            continue
        for proposal in compare(root, wanted[name][0], schema):
            entry = decide(proposal, decisions, ask)
            if isinstance(entry, str):
                still_open.append(entry)
            elif entry:
                enter(profile, *entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    for path, value in ((path, decisions), (Path(folder, f"v{source}_to_v{target}.json"), profile),
                        (Path(folder, profile["schema_file"]), schema)):
        path.write_text(json.dumps(value, indent=1) + "\n", "utf-8")
    return sorted(set(still_open))


def verify(newer, older):
    """Convert the newer project. Returns how many streams were compared, and what differs from the older one."""
    steps = load(version_label(saved_version(newer)), version_label(saved_version(older)))
    native, compared, problems = streams(older), 0, []
    for name, data in streams(newer).items():
        twin = steps.dataset(name)
        if twin not in native:
            continue
        compared += 1
        try:
            built, _, version = hbo.read(Migration(name, data, steps).write())
            wanted, _, wanted_version = hbo.read(native[twin])
        except ValueError as problem:
            problems.append(f"{name}: {problem}")
            continue
        if version != wanted_version:
            problems.append(f"{twin}: data version {version}, not {wanted_version}")
        built, wanted = _observe(built), _observe(wanted)
        problems += [f"{twin}: {type} does not exist there" for type in sorted(built.keys() - wanted.keys())]
        for type in sorted(built.keys() & wanted.keys()):
            problems += [f"{twin}: {type}.{field} is extra" for field in sorted(built[type].keys() - wanted[type].keys())]
            problems += [f"{twin}: {type}.{field} is missing" for field in sorted(wanted[type].keys() - built[type].keys())]
    return compared, problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("projects", nargs="*", help="NEWER.spp OLDER.spp")
    parser.add_argument("--corpus", help="a folder with one project, saved in several versions")
    parser.add_argument("--verify", action="store_true", help="test the profiles, write nothing")
    parser.add_argument("--non-interactive", action="store_true", help="list uncertain changes, do not ask")
    parser.add_argument("--out", default=DATA, help="where to write (default: the profiles folder)")
    args = parser.parse_args()
    paths = [path for _, path in reversed(references(args.corpus))] if args.corpus else args.projects
    if len(paths) < 2 or not args.corpus and len(paths) > 2:
        parser.error("give a newer and an older project, or a folder with projects of at least two versions")
    good = True
    for newer, older in zip(paths, paths[1:]):
        print(f"\n{Path(newer).name} -> {Path(older).name}")
        if args.verify:
            compared, problems = verify(newer, older)
            good = good and compared > 0 and not problems
            print(f"  {compared} streams compared, {len(problems)} differences")
        else:
            problems = map_pair(newer, older, args.out, ask=not args.non_interactive)
            print(f"  written, {len(problems)} left to decide")
        for problem in problems:
            print(f"    {problem}")
    sys.exit(not good)


if __name__ == "__main__":
    main()
