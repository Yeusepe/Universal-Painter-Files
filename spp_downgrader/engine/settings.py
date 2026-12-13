"""The Painter version in projectsettings.ini, a map that Qt wrote."""
import struct

DATASET = "projectsettings.ini"
PARTS = ("major", "minor", "patch")


def _key(text):
    name = text.encode("utf-16-be")
    return struct.pack(">I", len(name)) + name


def _numbers(data):
    """Where the file has the numbers of the versions that created and last saved the project."""
    found = {}
    for event in ("versionAtLastSave", "versionAtCreation"):
        for part in PARTS:
            key = _key(f"{event}/{part}") + b"\0\0\0\2\0"  # An integer follows.
            at = data.find(key)
            if at >= 0 and at + len(key) + 4 <= len(data):
                found[event, part] = at + len(key)
    return found


def read_version(data):
    """{"major": 12, "minor": 1, "patch": 0} of the last save, or None."""
    numbers = {key: struct.unpack_from(">I", data, at)[0] for key, at in _numbers(data).items()}
    for event in ("versionAtLastSave", "versionAtCreation"):
        if (event, "major") in numbers:
            return {part: numbers.get((event, part), 0) for part in PARTS if part != "patch" or (event, part) in numbers}


def write_version(data, version, *, inline):
    """Painter crashes when a project claims to be saved by a newer version than itself."""
    data = bytearray(data)
    if inline:
        _remove(data, "projectUUID")  # New in Painter 11, which also changed the framing.
    major, minor, _ = version
    for (_event, part), at in _numbers(data).items():
        struct.pack_into(">I", data, at, {"major": major, "minor": minor, "patch": 0}[part])
    return bytes(data)


def _keys(data):
    """The place and name of each setting. Values do not say how long they are, so look for the next name."""
    at = 4
    while at + 4 <= len(data):
        size = int.from_bytes(data[at:at + 4], "big")
        name = data[at + 4:at + 4 + size] if size <= 80 else b""
        if 4 <= size == len(name) and not size % 2 and not any(name[::2]) and all(32 <= char < 127 for char in name[1::2]):
            yield at, name.decode("utf-16-be")
            at += size + 3
        at += 1


def _remove(data, name):
    keys = [*_keys(data), (len(data), "")]
    for (start, key), (end, _) in reversed(list(zip(keys, keys[1:]))):
        if key == name:
            del data[start:end]
            data[:4] = struct.pack(">I", max(0, int.from_bytes(data[:4], "big") - 1))
