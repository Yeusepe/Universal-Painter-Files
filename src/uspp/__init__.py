"""USPP SDK. Archive operations depend only on the Python standard library."""
from .archive import Archive
from .diagnostics import Diagnostic, USPPError
from .models import ArchivePolicy, DatasetInfo, DecodePolicy, DecodedStream, ExportPolicy, MemberInfo, RasterAsset
from .validation import ValidationReport

__version__ = "0.1.0.dev0"


def open(path, **options):
    """Open an editable SDK project; use Archive for low-level source-byte access."""
    from .project import Project
    return Project.open(path, **options)


__all__ = ["Archive", "ArchivePolicy", "DatasetInfo", "MemberInfo", "RasterAsset",
           "DecodePolicy", "DecodedStream", "ConversionPlan", "ConversionResult", "Diagnostic", "USPPError", "ValidationReport",
           "SemanticDocument", "inspect_semantics", "TextureScope", "ImageInterpretation", "ExportPlan", "ExportPolicy", "ConverterRegistry",
           "ArchiveWriter", "WritePolicy", "EditPlan", "RenameLayer"]
__all__ += ["DatasetCsvConverter", "DatasetCsvScope"]
__all__ += ["ValueSelection", "SelectedValue", "select_values", "export_selection", "load_selections"]
__all__ += ["ResourcePolicy", "ResourceReference", "FileResourceResolver", "ResourceBundleConverter", "ResourceScope"]
__all__ += ["EvaluationBundle", "EvaluationBundleProvider"]
__all__ += ["PainterRemote", "PainterRemotePolicy", "PainterCapabilities"]
__all__ += ["CaptureSettings", "PreparedCapture", "prepare_capture"]
__all__ += ["capture_painter"]
__all__ += ["ResourceCandidate", "ResourceDiscovery", "discover_resources", "export_resource_discovery"]
__all__ += ["EmbeddedResource", "EmbeddedResources", "inspect_embedded_resources", "export_embedded_resource_inventory", "extract_embedded_resource"]
__all__ += ["NativeImage", "decode_embedded_image", "decode_image_dataset", "EmbeddedPngConverter", "EmbeddedPngScope"]
__all__ += ["Project", "open"]


def __getattr__(name):
    if name == "Project":
        from .project import Project
        return Project
    if name in ("NativeImage", "decode_embedded_image", "decode_image_dataset"):
        from . import native_image
        return getattr(native_image, name)
    if name in ("EmbeddedPngConverter", "EmbeddedPngScope"):
        from .converters import embedded_png
        return getattr(embedded_png, name)
    if name in ("EmbeddedResource", "EmbeddedResources", "inspect_embedded_resources", "export_embedded_resource_inventory", "extract_embedded_resource"):
        from . import embedded_resources
        return getattr(embedded_resources, name)
    if name in ("ResourceCandidate", "ResourceDiscovery", "discover_resources", "export_resource_discovery"):
        from . import resource_discovery
        return getattr(resource_discovery, name)
    if name == "capture_painter":
        from .painter_execution import capture_painter
        return capture_painter
    if name in ("CaptureSettings", "PreparedCapture", "prepare_capture"):
        from . import painter_capture
        return getattr(painter_capture, name)
    if name in ("PainterRemote", "PainterRemotePolicy", "PainterCapabilities"):
        from . import painter_remote
        return getattr(painter_remote, name)
    if name in ("EvaluationBundle", "EvaluationBundleProvider"):
        from . import evaluation_bundle
        return getattr(evaluation_bundle, name)
    if name in ("ResourcePolicy", "ResourceReference", "FileResourceResolver"):
        from . import resources
        return getattr(resources, name)
    if name in ("ResourceBundleConverter", "ResourceScope"):
        from .converters import resource_bundle
        return getattr(resource_bundle, name)
    if name in ("ValueSelection", "SelectedValue", "select_values", "export_selection", "load_selections"):
        from . import selection
        return getattr(selection, name)
    if name in ("DatasetCsvConverter", "DatasetCsvScope"):
        from .converters import dataset_csv
        return getattr(dataset_csv, name)
    if name in ("ConversionPlan", "ConversionResult"):
        from .backends import legacy
        return getattr(legacy, name)
    if name in ("SemanticDocument", "inspect_semantics"):
        from . import semantic
        return getattr(semantic, name)
    if name in ("TextureScope", "ImageInterpretation"):
        from . import evaluation
        return getattr(evaluation, name)
    if name in ("ExportPlan", "ConverterRegistry"):
        from .converters import base
        return getattr(base, name)
    if name in ("ArchiveWriter", "WritePolicy", "EditPlan", "RenameLayer"):
        from . import writer
        return getattr(writer, name)
    raise AttributeError(name)
