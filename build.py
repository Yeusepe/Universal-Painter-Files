"""Builds the converter and the plugin's ZIP for this kind of computer. First: pip install -r requirements-dev.txt"""
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parent
ENGINE, PLUGIN = ROOT / "spp_downgrader", ROOT / "universal_spp_plugin"
sys.path.insert(0, str(PLUGIN))
from lib import updater  # noqa: E402


def install(built, converter=PLUGIN / "bin/uspp_tool"):
    """Put the converter into the plugin. The one before it stays until this has worked."""
    new, old = converter.with_name("uspp_tool.new"), converter.with_name("uspp_tool.old")
    for leftover in (new, old):
        shutil.rmtree(leftover, ignore_errors=True)
    shutil.copytree(built, new)  # Links become files, because a ZIP that the plugin unpacks has none.
    if converter.exists():
        converter.rename(old)
    new.rename(converter)
    shutil.rmtree(old, ignore_errors=True)


def package(output):
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for path in sorted(PLUGIN.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                archive.write(path, path.relative_to(ROOT))


if __name__ == "__main__":
    subprocess.run([sys.executable, "-m", "PyInstaller", "uspp_tool.spec", "--noconfirm"], cwd=ENGINE, check=True)
    install(ENGINE / "dist/uspp_tool")
    output = ROOT / updater.asset_name_for_version(updater.PLUGIN_VERSION)
    package(output)
    print(f"built {output}")
