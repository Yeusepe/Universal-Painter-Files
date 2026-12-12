"""Optional mesh export through an Assimp library the caller selects."""
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import tempfile
from .._io import staged_directory
from ..errors import USPPError, fail


@contextmanager
def assimp(library):
    library = Path(library).resolve()
    dependencies = os.add_dll_directory(str(library.parent)) if os.name == "nt" else None
    try:
        try:
            dll = ctypes.CDLL(str(library))
            for name, arguments, result in (
                    ("aiImportFile", [ctypes.c_char_p, ctypes.c_uint], ctypes.c_void_p),
                    ("aiExportScene", [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint], ctypes.c_int),
                    ("aiReleaseImport", [ctypes.c_void_p], None), ("aiGetErrorString", [], ctypes.c_char_p)):
                function = getattr(dll, name)
                function.argtypes, function.restype = arguments, result
        except (OSError, AttributeError) as error:
            raise USPPError("MESH_CODEC_REQUIRED", "Cannot load the selected Assimp library", category="missing_resource") from error
        yield dll
    finally:
        if dependencies is not None:
            dependencies.close()


def export_mesh(raw, output, format, *, library, triangulate=False, budget):
    """Write scene.<format> and any sidecar files into a new directory."""
    if not format.isalnum():
        raise ValueError("format must be an Assimp export format id")

    def error(dll):
        return (dll.aiGetErrorString() or b"unknown Assimp error").decode("utf-8", "replace")
    with assimp(library) as dll, tempfile.TemporaryDirectory(prefix="uspp-mesh-") as temporary:
        source = Path(temporary) / "scene.assbin"
        source.write_bytes(raw)
        scene = dll.aiImportFile(str(source).encode(), 8 if triangulate else 0)
        if not scene:
            fail("MESH_IMPORT_FAILED", error(dll), category="unsupported")
        try:
            with staged_directory(output) as stage:
                target = stage / f"scene.{format}"
                if dll.aiExportScene(scene, format.encode(), str(target).encode(), 0):
                    fail("MESH_EXPORT_FAILED", error(dll), category="unsupported")
                if not target.is_file() or sum(p.stat().st_size for p in stage.rglob("*")) > budget.limits.max_output_bytes:
                    fail("MESH_EXPORT_FAILED", "Mesh export wrote no file or exceeded the output limit", category="output")
                budget.check()
        finally:
            dll.aiReleaseImport(scene)
    return Path(output).absolute() / target.name
