"""Packs Painter projects into .uspp archives and rebuilds them for other Painter versions."""
import os
import sys


def progress(fraction, message):
    """Tell the plugin how far the work is; a negative fraction means "busy"."""
    if os.environ.get("USPP_PROGRESS"):
        sys.stdout.write(f"__USPP_PROGRESS__\t{fraction:.4f}\t{message}\n")
        sys.stdout.flush()
