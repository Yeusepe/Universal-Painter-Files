"""Read, edit and convert Substance 3D Painter projects.

    with uspp.open("helmet.uspp") as project:
        project.layers[0].name = "Retouched"
        project.save("edited.uspp")
"""
from .archive import Archive
from .converter import Converter, Plan
from .errors import Limits, USPPError
from .hbo import RawValue
from .image import Image
from .project import Asset, Node, Project

__version__ = "0.1.0.dev0"
__all__ = ["Archive", "Asset", "Converter", "Image", "Limits", "Node", "Plan", "Project", "RawValue", "USPPError", "open"]
open = Project
