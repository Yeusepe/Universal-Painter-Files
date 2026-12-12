"""Universal SPP SDK: read, edit and convert Substance 3D Painter projects.

    with uspp.open("helmet.uspp") as project:
        project.layers[0].name = "Retouched"
        project.save("edited.uspp")
"""
from .archive import Archive, ValidationReport
from .assets import Asset
from .codecs.image import Image
from .converter import ConversionPlan, Converter
from .errors import Diagnostic, Limits, USPPError
from .project import Node, Project, RawValue, ResourceReference, SampleBlock, Values

__version__ = "0.1.0.dev0"
__all__ = ["Archive", "Asset", "ConversionPlan", "Converter", "Diagnostic", "Image", "Limits", "Node", "Project",
           "RawValue", "ResourceReference", "SampleBlock", "USPPError", "ValidationReport", "Values", "open"]


def open(path, **options):
    """Open a project; see Project.open()."""
    return Project.open(path, **options)
