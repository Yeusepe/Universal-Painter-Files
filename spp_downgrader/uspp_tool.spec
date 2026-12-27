# PyInstaller spec for uspp_tool.exe, the converter that the Painter plugin runs.
# Build with ..\build.ps1, or run `pyinstaller uspp_tool.spec --noconfirm` in this folder.
from PyInstaller.utils.hooks import collect_dynamic_libs, copy_metadata

a = Analysis(
    ["uspp_tool.py"],
    binaries=collect_dynamic_libs("h5py"),  # HDF5 itself, which PyInstaller can miss.
    datas=[("profiles/*.json", "profiles"), *copy_metadata("pylibjpeg-openjpeg")],  # With its license.
    hiddenimports=["h5py.defs", "h5py.utils", "h5py._proxy", "h5py.h5ac", "lz4._version", "pyspng._pyspng_c", "_openjpeg"],
    excludes=["tkinter", "PySide2", "PySide6", "PyQt5"],
)
exe = EXE(PYZ(a.pure), a.scripts, exclude_binaries=True, name="uspp_tool", upx=False, console=True)
COLLECT(exe, a.binaries, a.datas, name="uspp_tool", upx=False)
