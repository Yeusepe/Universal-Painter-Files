"""Project-owned source assets and existing image/Assimp codecs."""
from contextlib import contextmanager
import ctypes
import io
import os
from pathlib import Path
import shutil
import struct
import tempfile

from .diagnostics import USPPError, fail
from .exporters import staged_file, staged_directory
from .models import ExportPolicy, ExportBudget, freeze, plain
from .writer import _LimitedWriter


class Asset:
    """A logical source dataset, including opaque/unrecognized resource data."""
    def __init__(self, project, dataset):
        self.project, self.dataset = project, dataset
        self._index_loaded, self._index = False, None

    @property
    def id(self):
        self.project._check()
        return self.dataset.path

    @property
    def kind(self):
        path = self.id
        if path.endswith('.assbin'):
            return 'mesh'
        if path.startswith('resources/') and '/.alg_meta/' not in path and path.endswith('.image'):
            return 'image'
        return 'data'

    def to_dict(self):
        result = dict(id=self.id, kind=self.kind, **self.dataset.to_dict())
        try:
            if self.index is not None:
                result['index'] = plain(self.index)
        except USPPError as error:
            if error.diagnostic.category == 'cancelled':
                raise
            result['index_diagnostic'] = error.diagnostic.to_dict()
        return result

    @property
    def index(self):
        """Observed S4TID fields/references; coordinate meaning is not inferred."""
        self.project._check()
        if self._index_loaded or self.kind != 'image':
            return self._index
        with self.open() as source:
            prefix = bytearray()
            while len(prefix) < 8:
                chunk = source.read(min(8-len(prefix),self.project.archive.policy.max_read_bytes))
                if not chunk:
                    break
                prefix.extend(chunk)
            if prefix == b'.S4TID..':
                output = io.BytesIO()
                limited = _LimitedWriter(output,self.project.archive.policy.max_json_bytes,self.project._check)
                limited.write(prefix)
                shutil.copyfileobj(source,limited,min(1024**2,self.project.archive.policy.max_read_bytes))
                self._index = freeze(_image_index(output.getvalue(),self))
        self._index_loaded = True
        return self._index

    def open(self):
        return self.project.open_dataset(self.id)

    def image(self, *, policy=None):
        """Decode stored samples; unknown layouts keep their raw asset access."""
        from .native_image import decode_image_dataset
        if self.index is not None:
            fail('ASSET_IMAGE_INDEX', 'Select a referenced image asset; this source is an index, not a pixel buffer', category='unsupported')
        return decode_image_dataset(self.project.archive, self.id, policy=policy,
            decode_policy=self.project.decode_policy, cancel=self.project._cancel)

    def export(self, output, *, format='raw', policy=None, alpha_mode=None, assimp_library=None, triangulate=False, filename=None):
        """Raw/PNG/pixels use a file; mesh formats use a new directory with sidecars."""
        self.project._check()
        policy = policy if policy is not None else ExportPolicy()
        budget = ExportBudget(policy, self.project._cancel)
        if format not in ('raw', 'png', 'pixels'):
            if self.kind != 'mesh' or assimp_library is None:
                fail('ASSET_FORMAT_UNSUPPORTED', 'Mesh export requires a mesh asset and a caller-selected Assimp library', category='unsupported')
            return _export_mesh(self, output, format, assimp_library, triangulate, policy, budget, filename)
        with staged_file(self.project.archive, output) as target:
            limited = _LimitedWriter(target, policy.max_output_bytes, budget.check)
            if format == 'raw':
                with self.open() as source:
                    shutil.copyfileobj(source, limited, min(1024**2, self.project.archive.policy.max_read_bytes))
            else:
                image = self.image(policy=policy)
                limited.write(image.pixels if format == 'pixels' else image.to_png(alpha_mode=alpha_mode, policy=policy, cancel=self.project._cancel))
            budget.check()
        return Path(output).absolute()


def _image_index(raw, asset):
    def invalid():
        fail('ASSET_INDEX_INVALID', 'Image index framing does not fit its source bytes', category='unsupported', dataset=asset.id)
    if len(raw) < 20:
        invalid()
    first, second, count = struct.unpack_from('>III',raw,8)
    if count > (len(raw)-20)//12:
        invalid()
    position, entries = 20, []
    for _ in range(count):
        asset.project._check()
        if len(raw)-position < 12:
            invalid()
        x, y, length = struct.unpack_from('>III',raw,position)
        position += 12
        if length > len(raw)-position:
            invalid()
        identifier = raw[position:position+length]
        position += length
        try:
            text = identifier.decode('utf-8')
        except UnicodeError:
            text = None
        path = asset.id.rpartition('/')[0]+'/'+text if text is not None else None
        entries.append(dict(indices=[x,y],identifier=text,identifier_bytes=identifier,
            asset_id=path if path in asset.project.archive._dataset_map else None))
    if position != len(raw):
        invalid()
    return dict(magic='.S4TID..',header_words=[first,second],entries=entries,
                interpretation='observed_source_index_words_and_references')


class _Format(ctypes.Structure):
    _fields_ = [('id',ctypes.c_char_p), ('description',ctypes.c_char_p), ('extension',ctypes.c_char_p)]


@contextmanager
def _assimp(library):
    library = Path(library).resolve()
    dependency = os.add_dll_directory(str(library.parent)) if os.name == 'nt' else None
    try:
        try:
            dll = ctypes.CDLL(str(library))
            dll.aiImportFile.argtypes, dll.aiImportFile.restype = [ctypes.c_char_p,ctypes.c_uint], ctypes.c_void_p
            dll.aiExportScene.argtypes, dll.aiExportScene.restype = [ctypes.c_void_p,ctypes.c_char_p,ctypes.c_char_p,ctypes.c_uint], ctypes.c_int
            dll.aiReleaseImport.argtypes, dll.aiReleaseImport.restype = [ctypes.c_void_p], None
            dll.aiGetErrorString.argtypes, dll.aiGetErrorString.restype = [], ctypes.c_char_p
        except (OSError, AttributeError) as error:
            raise USPPError('MESH_CODEC_REQUIRED', 'Cannot load the configured Assimp import/export API', category='missing_resource') from error
        yield dll
    finally:
        if dependency is not None:
            dependency.close()


def _formats(dll):
    # The C API without owned descriptors can return a destroyed Exporter's storage.
    release = getattr(dll, 'aiReleaseExportFormatDescription', None)
    if release is None:
        fail('MESH_FORMAT_INVENTORY_UNAVAILABLE', 'This Assimp C API has no owned format descriptors; select an export format explicitly', category='unsupported')
    release.argtypes, release.restype = [ctypes.POINTER(_Format)], None
    dll.aiGetExportFormatCount.argtypes, dll.aiGetExportFormatCount.restype = [], ctypes.c_size_t
    dll.aiGetExportFormatDescription.argtypes, dll.aiGetExportFormatDescription.restype = [ctypes.c_size_t], ctypes.POINTER(_Format)
    result = []
    for index in range(dll.aiGetExportFormatCount()):
        descriptor = dll.aiGetExportFormatDescription(index)
        try:
            item = descriptor.contents
            result.append(dict(id=item.id.decode('utf-8'), description=item.description.decode('utf-8'), extension=item.extension.decode('utf-8')))
        finally:
            release(descriptor)
    return result


def mesh_formats(assimp_library):
    """Formats supported by the selected library, without an SDK format/version table."""
    with _assimp(assimp_library) as dll:
        return _formats(dll)


def _export_mesh(asset, output, format, library, triangulate, policy, budget, filename):
    name = filename if filename is not None else 'scene.' + format
    if Path(name).name != name or name in ('.', '..'):
        raise ValueError('Mesh filename must be a single filename in the output directory')
    with _assimp(library) as dll:
        with tempfile.TemporaryDirectory(prefix='uspp-mesh-') as temporary:
            source_path = Path(temporary)/'scene.assbin'
            asset.export(source_path, policy=policy)
            budget.check()
            scene = dll.aiImportFile(str(source_path).encode('utf-8'), 8 if triangulate else 0)
            if not scene:
                fail('MESH_IMPORT_FAILED', (dll.aiGetErrorString() or b'Assimp import failed').decode('utf-8','replace'), category='unsupported')
            try:
                with staged_directory(asset.project.archive, output) as stage:
                    if dll.aiExportScene(scene, format.encode('utf-8'), str(stage/name).encode('utf-8'), 0):
                        fail('MESH_EXPORT_FAILED', (dll.aiGetErrorString() or b'Assimp export failed').decode('utf-8','replace'), category='unsupported')
                    files = [p for p in stage.rglob('*') if p.is_file()]
                    if not (stage/name).is_file() or (stage/name).stat().st_size == 0 or sum(p.stat().st_size for p in files) > policy.max_output_bytes:
                        fail('MESH_OUTPUT_INVALID', 'Mesh exporter produced no main file or exceeded output byte policy', category='policy')
                    budget.check()
            finally:
                dll.aiReleaseImport(scene)
    return Path(output).absolute()/name
