# PyInstaller spec for uspp_tool, the converter that the Painter plugin runs.
# Build with ../build.py, or run `pyinstaller uspp_tool.spec --noconfirm` in this folder.
import sys

from PyInstaller.utils.hooks import collect_dynamic_libs, copy_metadata

a = Analysis(
    ["uspp_tool.py"],
    binaries=collect_dynamic_libs("h5py"),  # HDF5 itself, which PyInstaller can miss.
    datas=[("profiles/*.json", "profiles"), *copy_metadata("pylibjpeg-openjpeg")],  # With its license.
    hiddenimports=["h5py.defs", "h5py.utils", "h5py._proxy", "h5py.h5ac", "lz4._version", "pyspng._pyspng_c", "_openjpeg",
                   *{"win32": ["win32com.shell.shell", "win32com.server.policy"], "darwin": ["send2trash.mac"]}.get(sys.platform, [])],
    excludes=["tkinter", "PySide2", "PySide6", "PyQt5"],
)
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="uspp_tool", upx=False, console=True)
COLLECT(exe, a.binaries, a.datas, name="uspp_tool", upx=False)
