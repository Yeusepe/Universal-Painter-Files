"""Says in plain words what a conversion loses. The words are in lossiness_messages.json."""
from fnmatch import fnmatchcase
import re

from .profile import read_json


def _readable(name):
    """'DataColorGradingParametersV2' becomes 'color grading parameters'."""
    name = re.sub(r"^(Data|Settings)|V2$", "", name.split(".")[-1])
    return " ".join(re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", name)).lower() or name.lower()


def _message(rules, name):
    if name in rules.get("exact", {}):
        return rules["exact"][name]
    fits = (pattern["message"] for pattern in rules.get("patterns", ()) if fnmatchcase(name, pattern["match"]))
    return next(fits, None) or rules["generic"].replace("{human}", _readable(name))


def general_losses(profile):
    """What this conversion can lose in any project. Renames and plain changes of form lose nothing."""
    messages = read_json("lossiness_messages.json")
    found = {_message(messages["blacklist"], name) for name in profile.blacklist}
    found |= {_message(messages["field_retype"], name) for name in profile.retyped_fields}
    if not profile.registry:
        found.add(messages["codec"]["exact"]["legacy_color_management"])
    return sorted(found)
