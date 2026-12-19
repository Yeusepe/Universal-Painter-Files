"""What differs between Painter versions, read from the data files in profiles/.

There is one file per step between neighbouring versions, such as v11_to_v10.json. Hand-written
additions live beside it in v11_to_v10.overrides.json. Longer conversions run the steps in order.
"""
from collections import defaultdict
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import sys

DATA = Path(getattr(sys, "_MEIPASS", Path(__file__).parents[1])) / "profiles"


def read_json(name):
    return json.loads((DATA / name).read_text("utf-8"))


def version_key(label, missing=0):
    """'12.1.5' as numbers. A patch or minor that is not given counts as `missing`."""
    parts = [int(part) for part in str(label).split(".") if part]
    return tuple((parts + [missing] * 3)[:3])


def version_label(label):
    """The version without its patch, as profiles spell it: '9', '12.1'."""
    major, minor, _ = version_key(label)
    return f"{major}.{minor}" if minor else str(major)


def _merge(base, extra):
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        elif isinstance(value, list) and isinstance(base.get(key), list):
            base[key] = base[key] + [item for item in value if item not in base[key]]
        else:
            base[key] = value
    return base


class Step:
    """The conversion from one Painter version to the one before it."""

    def __init__(self, rules):
        self.rules = rules
        self.source, self.target = str(rules.get("from")), str(rules.get("to"))
        self.registry = rules.get("target_format") == "registry"
        self.schema = rules.get("schema") or (
            read_json("common_types.json") | read_json(rules["schema_file"]) if "schema_file" in rules else {})
        self.schema = self.schema | rules.get("schema_add", {})
        self.defaults = rules.get("defaults", {})
        self.blacklist = set(rules.get("blacklist", ()))
        self.type_rename = rules.get("type_rename", {})
        self.dataset_renames = rules.get("dataset_renames", {})
        self.primitive_retype = {int(old): new for old, new in rules.get("primitive_retype", {}).items()}
        self.bakers = rules.get("baking_baker_id_rename", {})
        self.tweaks = rules.get("baking_tweak_rename", {})
        self.baking_schema = rules.get("baking_schema") or (
            read_json(rules["baking_schema_file"]) if "baking_schema_file" in rules else {})
        self.fields = defaultdict(dict)  # {type: {field: {rule: value}}}
        for rule in ("field_value_transform", "field_retype", "field_rekind", "field_rename"):
            for key, value in rules.get(rule, {}).items():
                type, name = key.split(".")
                self.fields[type].setdefault(name, {})[rule] = value

    def data_version(self, dataset, version):
        """The stream version that the target expects of a dataset."""
        versions = self.rules.get("data_version_map", {})
        if dataset in versions:
            return versions[dataset]
        for pattern, limit in versions.items():
            if "*" in pattern and fnmatchcase(dataset, pattern):
                return min(version, limit)
        return min(version, self.rules.get("target_max_data_version") or version)


class Profile:
    """The steps of one conversion."""

    def __init__(self, steps):
        self.steps = steps
        self.target, self.registry, self.schema = steps[-1].target, steps[-1].registry, steps[-1].schema
        self.blacklist = {name for step in steps for name in step.blacklist}
        self.retyped_fields = {name for step in steps for name in step.rules.get("field_retype", ())}
        self.renamed_types = {name for step in steps for name in step.type_rename}

    def dataset(self, name):
        for step in self.steps:
            name = step.dataset_renames.get(name, name)
        return name

    def data_version(self, dataset, version):
        for step in self.steps:
            dataset = step.dataset_renames.get(dataset, dataset)
            version = step.data_version(dataset, version)
        return version


def _steps():
    """{source: {target: file name}}, newest target first."""
    steps = defaultdict(dict)
    for path in DATA.glob("v*_to_v*.json"):
        if match := re.fullmatch(r"v([\d.]+)_to_v([\d.]+)\.json", path.name):
            steps[match[1]][match[2]] = path.name
    return {source: dict(sorted(targets.items(), key=lambda item: version_key(item[0]), reverse=True))
            for source, targets in steps.items()}


def _step(name):
    rules, extra = read_json(name), DATA / f"{name[:-5]}.overrides.json"
    return Step(_merge(rules, json.loads(extra.read_text("utf-8"))) if extra.exists() else rules)


def _known(version, steps, same_major=False):
    """The newest version we have a step for that is not newer than this one.

    Versions between two steps share a file format, and Painter opens older files itself.
    """
    known = steps.keys() | {target for targets in steps.values() for target in targets}
    limit = version_key(version, missing=999)
    fits = [label for label in known if version_key(label) <= limit
            and (not same_major or version_key(label)[0] == limit[0])]
    return version if version in known or not fits else max(fits, key=version_key)


def snap_target(version):
    return _known(version, _steps())


def load(source, target):
    """The conversion between two versions, or None when there is none."""
    steps = _steps()
    start, end = _known(source, steps, same_major=True), _known(target, steps)
    routes = {start: []}
    waiting = [start]
    for version in waiting:
        for lower, name in steps.get(version, {}).items():
            if lower not in routes:
                routes[lower] = routes[version] + [name]
                waiting.append(lower)
    names = routes.get(end)
    if not names and version_key(source)[0] == version_key(target)[0]:
        # Versions without a step between them share a format: use the step that produces it.
        makers = {lower: origin for origin in sorted(steps, key=version_key, reverse=True) for lower in steps[origin]}
        fits = [target] if target in makers else [label for label in makers if version_key(label)[0] == version_key(target)[0]]
        if fits:
            lower = max(fits, key=version_key)
            names = [steps[makers[lower]][lower]]
    return Profile([_step(name) for name in names]) if names else None


def versions_below(source):
    """This version and every older one it converts to, newest first."""
    steps = _steps()
    found = [_known(source, steps, same_major=True)]
    for version in found:
        found.extend(lower for lower in steps.get(version, {}) if lower not in found)
    return sorted({source, *found}, key=version_key, reverse=True)
