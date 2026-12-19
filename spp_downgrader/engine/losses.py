"""Says in plain words what a conversion loses. The words are in lossiness_messages.json."""
from fnmatch import fnmatchcase
import re

from .profile import read_json, version_key


def _readable(name):
    """'DataColorGradingParametersV2' becomes 'color grading parameters'."""
    name = re.sub(r"^(Data|Settings)|V2$", "", name.split(".")[-1])
    return " ".join(re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", name)).lower() or name.lower()


def _message(rules, name):
    if name in rules.get("exact", {}):
        return rules["exact"][name]
    fits = (pattern["message"] for pattern in rules.get("patterns", ()) if fnmatchcase(name, pattern["match"]))
    return next(fits, None) or rules["generic"].replace("{human}", _readable(name))


def unreadable_images(archive, target):
    """Newer versions store large baked maps as JPEG 2000. Painter cannot decode that before 9.1, and shows them empty."""
    if version_key(target) >= (9, 1, 0):
        return []
    count = sum(name.startswith("resources/") and "/.alg_meta/" not in name and _is_jpeg_2000(archive, name)
                for name in archive.datasets)
    return [f"{count} baked maps or images are stored in a format that Painter cannot read before version 9.1. "
            "They will be empty until you bake or import them again."] if count else []


def _is_jpeg_2000(archive, name):
    with archive.open(archive.payload(name)) as payload:
        head = payload.read(1024)
    return head.startswith(b"\0\0\0\x0c") and b"jP  \r\n\x87\n" in head


def general_losses(profile):
    """What this conversion can lose in any project. Renames and plain changes of form lose nothing."""
    messages = read_json("lossiness_messages.json")
    found = {_message(messages["blacklist"], name) for name in profile.blacklist}
    found |= {_message(messages["field_retype"], name) for name in profile.retyped_fields}
    if not profile.registry:
        found.add(messages["codec"]["exact"]["legacy_color_management"])
    return sorted(found)
