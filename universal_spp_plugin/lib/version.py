"""Running-Painter revision from its application or JavaScript API."""
import importlib
import re
import sys


def parse_label(s):
    """'10.0.1' / '12.1' / (12,1,0) -> 'major.minor' label ('12.1', '10'). None if unparseable."""
    if isinstance(s, (list, tuple)):
        nums = [int(x) for x in s[:2]]
    else:
        m = re.findall(r"\d+", str(s))
        if not m:
            return None
        nums = [int(x) for x in m[:2]]
    if not nums:
        return None
    major = nums[0]
    minor = nums[1] if len(nums) > 1 else 0
    return f"{major}.{minor}" if minor else str(major)


def running_binary():
    """Absolute path to the running Painter executable, or None. The plugin runs INSIDE
    Painter, so the install dir is an ancestor of substance_painter.__file__ and of
    sys.executable. We walk up from each until we find the dir that actually contains
    'Adobe Substance 3D Painter.exe' -- no path-shape or label assumptions, works wherever
    Painter is installed."""
    import os
    EXE = "Adobe Substance 3D Painter.exe"
    starts = []
    try:
        import substance_painter
        f = getattr(substance_painter, "__file__", None)
        if f:
            starts.append(f)
    except Exception:
        pass
    if getattr(sys, "executable", None):
        starts.append(sys.executable)
        # sys.executable may itself be the Painter exe (embedded interpreter)
        if os.path.basename(sys.executable).lower() == EXE.lower():
            return sys.executable
    for start in starts:
        d = os.path.dirname(os.path.abspath(start))
        for _ in range(10):
            exe = os.path.join(d, EXE)
            if os.path.exists(exe):
                return exe
            parent = os.path.dirname(d)
            if parent == d:
                break
            d = parent
    return None


def detect_running():
    """-> 'major.minor' label for the running Painter, or None."""
    # Painter 8.3 introduced the Python application version API.
    try:
        app = importlib.import_module("substance_painter.application")
        for getter in ("version_info", "version"):
            fn = getattr(app, getter, None)
            if callable(fn):
                label = parse_label(fn())
                if label:
                    return label
    except Exception:
        pass
    # Older releases such as 8.1.1 expose the version through JavaScript.
    try:
        js = importlib.import_module("substance_painter.js")
        return parse_label(js.evaluate("alg.version.painter"))
    except Exception:
        return None
