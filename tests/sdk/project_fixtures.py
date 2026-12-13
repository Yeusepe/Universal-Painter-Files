"""A small project with layers, strokes and a type the SDK does not know."""
import struct
from pathlib import Path
import zipfile
from .fixtures import archive_file
from .hbo_fixtures import InlineFixture


def _untagged(node):
    """Registry arrays do not tag each item, and their code 9 is 32-bit."""
    name, fields = node
    def value(code, data):
        return _untagged(data) if code == 18 else [value(*item) for item in data] if code == 19 else data[:4] if code == 9 else data
    return name, [(field, code, value(code, data)) for field, code, data in fields]


def language_project(directory, *, name="project.uspp", points=1400, images=False, builder=InlineFixture):
    keys = [('DataStroke3DKey', [('position', 3, struct.pack('<3f', i/100, .25, .5)),
                               ('pressure', 1, struct.pack('<f', 1))]) for i in range(points)]
    stroke = ('DataStroke3D', [('points', 19, [(18, key) for key in keys])])
    uniform = ('DataSourceUniform', [('channelTypes',21,struct.pack('<Q',2)),('color',3,struct.pack('<3f',.25,.5,.75))])
    fill = ('DataActionFill', [('sources',19,[(18,uniform)])])
    layer = ('DataLayerColor', [('label', 16, b'Ink'), ('opacity', 1, struct.pack('<f', .75)),
                               ('bits', 15, bytes(range(8))), ('stroke', 18, stroke),
                               ('actions',18,('DataStackActions',[('items',19,[(18,fill)])]))])
    channel = ('DataChannel',[('type',9,struct.pack('<Q',1))])
    stack = ('DataMaterialStack',[('stack',18,('DataStackLayers',[('items',19,[(18,layer)])])),
                                  ('channels',19,[(18,channel)])])
    material = ('DataMaterial',[('sceneMaterialName',16,b'Surface'),('stacks',19,[(18,stack)])])
    future = ('FutureApplicationFeature', [('mode', 16, b'future'),('mode',16,b'future')])
    root = ('DataDocument', [('materials', 19, [(18, material)]), ('future', 18, future)])
    datasets, members = {'paint/document.bin':dict(data_file='doc.bin')}, {'doc.bin':builder().build(root if builder is InlineFixture else _untagged(root))}
    if images:
        from .native_image_fixtures import native_image_blob
        datasets['resources/sample.image'] = dict(data_file='image.bin')
        members['image.bin'] = native_image_blob('BGRA8',bytes((30,20,10,255,60,50,40,128)),icc_profile=b'ICC\0\xff')
    return archive_file(directory, name=name, datasets=datasets, members=members)


def language_spp(directory, *, name="project.spp", points=1400, images=False, builder=InlineFixture):
    import h5py
    import numpy as np
    source = Path(directory) / name
    fixture = language_project(directory, name=name + '.uspp', points=points, images=images, builder=builder)
    with zipfile.ZipFile(fixture) as archive, h5py.File(source, 'w') as native:
        native.attrs['revision'] = np.uint32(17)
        native.create_dataset('paint/document.bin', data=np.frombuffer(archive.read('doc.bin'), dtype='u1'))
        native.create_dataset('opaque', data=np.frombuffer(b'\0uninterpreted\xff', dtype='u1'))
        native.create_dataset('numbers', data=np.arange(6, dtype='>u2').reshape(2, 3))
        if images:
            native.create_dataset('resources/sample.image', data=np.frombuffer(archive.read('image.bin'),dtype='u1'))
    return source
