"""A logical dataset of a project, whether or not its format is understood."""
from pathlib import Path
from ._io import LimitedWriter, staged_file
from .codecs.image import TILE_INDEX_MAGIC, decode_image, parse_tile_index
from .errors import Budget, fail


class Asset:
    def __init__(self, project, info):
        self.project, self.info, self.id = project, info, info.path

    @property
    def kind(self):
        if self.id.endswith(".assbin"):
            return "mesh"
        if self.id.startswith("resources/") and "/.alg_meta/" not in self.id and self.id.endswith(".image"):
            return "image"
        return "data"

    def open(self):
        return self.project.archive.open_dataset(self.id)

    def read(self):
        return self.project.archive.read_dataset(self.id)

    @property
    def _options(self):
        return dict(limits=self.project.archive.limits, cancel=self.project.archive.cancel)

    @property
    def tiles(self):
        """Tile images of an index asset as ((x, y), Asset or None); None for any other asset."""
        with self.open() as source:
            if source.read(8) != TILE_INDEX_MAGIC:
                return None
        folder, assets = self.id.rpartition("/")[0], self.project.archive.datasets
        paths = [(position, f"{folder}/{name.decode('utf-8', 'replace')}") for position, name in
                 parse_tile_index(self.read(), **self._options)[1]]
        return [(position, Asset(self.project, assets[path]) if path in assets else None) for position, path in paths]

    def image(self):
        """Decode the stored samples of an image asset."""
        if self.tiles is not None:
            fail("ASSET_IS_INDEX", "This asset lists tile images; decode the ones in .tiles", category="unsupported", dataset=self.id)
        return decode_image(self.read(), **self._options)

    def export(self, output, *, format="raw", alpha_mode=None, assimp_library=None, triangulate=False):
        """Write raw, png or pixels to a new file, or a mesh format to a new directory."""
        budget = Budget(**self._options)
        if format not in ("raw", "png", "pixels"):
            if self.kind != "mesh" or assimp_library is None:
                fail("ASSET_FORMAT", "Mesh export needs a mesh asset and an Assimp library", category="unsupported")
            from .codecs.mesh import export_mesh
            return export_mesh(self.read(), output, format, library=assimp_library, triangulate=triangulate, budget=budget)
        with staged_file(output) as (_, stream):
            target = LimitedWriter(stream, budget)
            if format == "raw":
                for chunk in self.project.archive.chunks(self.info.data_file, budget):
                    target.write(chunk)
            else:
                image = self.image()
                target.write(image.pixels if format == "pixels" else image.to_png(alpha_mode=alpha_mode))
        return Path(output).absolute()
