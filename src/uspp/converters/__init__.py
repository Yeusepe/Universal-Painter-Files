"""Trusted, explicitly registered converters; no archive-directed code loading."""
from importlib import import_module
from .base import Converter, ConverterRegistry, ExportPlan
from ..models import ExportPolicy

_EXPORTS = {
    "TextureBundleConverter": "texture_bundle",
    "MaterialXConverter": "materialx", "MaterialXSettings": "materialx",
    "DatasetCsvConverter": "dataset_csv", "DatasetCsvScope": "dataset_csv",
    "ResourceBundleConverter": "resource_bundle", "ResourceScope": "resource_bundle",
    "EmbeddedPngConverter": "embedded_png", "EmbeddedPngScope": "embedded_png",
}
__all__ = ["Converter", "ConverterRegistry", "ExportPlan", "ExportPolicy", *_EXPORTS]


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    return getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)


def __dir__():
    return sorted(set(globals()) | set(__all__))
