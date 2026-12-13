"""Consumer scenarios; native fixtures are independent of the project model."""
from pathlib import Path
import struct
import tempfile
import threading
import unittest
import zipfile
import cbor2
import uspp
from uspp import RawValue, USPPError
from .fixtures import archive_file
from .hbo_fixtures import InlineFixture, RegistryFixture


def project_file(base, *, registry=False, unknown=False):
    builder = RegistryFixture() if registry else InlineFixture()
    def array(objects):
        return objects if registry else [(18, item) for item in objects]
    points = [('DataStrokeKey', [('position', 2, struct.pack('<2f', i/100, 0.25)),
                               ('time', 1, struct.pack('<f', i/10))]) for i in range(300)]
    stroke = ('DataStroke', [('points', 19, array(points)), ('pressure', 19, [])])
    layer = ('DataLayerColor', [('label', 16, b'Ink'), ('opacity', 1, struct.pack('<f', 0.75)),
        ('stroke', 18, stroke), ('bits', 15, bytes(range(8)))])
    future = ('FutureApplicationFeature', [('mode', 16, b'experimental')])
    root = ('DataDocument', [('layers', 19, array([layer])), ('future', 18, future)])
    raw = builder.build(root)
    datasets = {'paint/document.bin': dict(data_file='document.bin'), 'opaque': dict(data_file='opaque.bin')}
    members = {'document.bin': raw, 'opaque.bin': b'unrecognized file format'}
    if unknown:
        datasets['unknown'] = dict(data_file='unknown.bin')
        members['unknown.bin'] = InlineFixture().build(('Mystery', [('data', 23, b'unknown')]))
    return archive_file(base, datasets=datasets, members=members)


def model_file(base, registry=False, mask_code=21):
    """A document with one of every relation the model names."""
    def objects(items):
        return items if registry else [(18, item) for item in items]
    # The 64-bit mask keeps user channel 64 in bit 14; the 128-bit mask uses bit 64.
    mask = (1 << 0) | (1 << 1) | (1 << (14 if mask_code == 21 else 64)) | (1 << 40)
    uniform = ('DataSourceUniform', [('channelTypes', mask_code, mask.to_bytes(8 if mask_code == 21 else 16, 'little')),
                                     ('color', 3, struct.pack('<3f', .25, .5, .75))])
    bitmap = ('DataSourceBitmap', [('channelTypes', 21, struct.pack('<Q', 1)),
                                   ('bitmap', 18, ('DataBitmap', [('urlToBitmapRes', 16, b'resources/test.image')]))])
    future = ('FutureApplicationFeature', [('value', 15, b'\x00\xff123456')])
    fill = ('DataActionFill', [('sources', 19, objects([uniform, bitmap, future])),
                               ('uvTransformation', 18, ('Data2DTransformation', [('scaleFactors', 2, struct.pack('<2f', 2, 2))]))])
    leaf = ('DataLayerColor', [('label', 16, b'Ink'), ('enabled', 10, b'\xff'), ('opacity', 1, struct.pack('<f', .75)),
                               ('actions', 18, ('DataStackActions', [('items', 19, objects([fill, future]))])),
                               ('maskActions', 18, None)])
    group = ('DataLayerGroup', [('label', 16, b'Group'), ('subStack', 18, ('DataStackLayers', [('items', 19, objects([leaf, future]))]))])
    channel = ('DataChannel', [('type', 9, (1).to_bytes(4 if registry else 8, 'little'))])
    stack = ('DataMaterialStack', [('stack', 18, ('DataStackLayers', [('items', 19, objects([group]))])), ('channels', 19, objects([channel]))])
    material = ('DataMaterial', [('sceneMaterialName', 16, b'Surface'), ('stacks', 19, objects([stack]))])
    raw = (RegistryFixture() if registry else InlineFixture()).build(('DataDocument', [('materials', 19, objects([material]))]))
    return archive_file(base, datasets={'paint/document.bin': dict(data_file='doc.bin'), 'resources/test.image': dict(data_file='image.bin')},
                        members={'doc.bin': raw, 'image.bin': b'not decoded'})


class ProjectTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def assert_error(self, code, action):
        with self.assertRaises(USPPError) as caught:
            action()
        self.assertEqual(caught.exception.code, code, caught.exception)

    def test_edits_survive_saving_twice_and_change_nothing_else(self):
        for registry in (False, True):
            with self.subTest(registry=registry), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                source = project_file(base, registry=registry)
                original = source.read_bytes()
                extra = {'bytes': bytes(range(256)), 'large': 2**128 + 1, 'list': [1, None]}
                with uspp.open(source) as project:
                    layer, = project.layers
                    self.assertEqual((layer.name, layer.kind, layer.opacity, layer['opacity']), ('Ink', 'layer', .75, .75))
                    self.assertEqual(layer['bits'], RawValue(15, bytes(range(8))))
                    layer.name = 'Retouched'
                    layer.opacity = .5
                    layer['added'] = extra
                    extra['list'].append('later changes to the original must not leak in')
                    self.assertTrue(project.edited)
                    self.assertEqual(project.save(base / 'edited.uspp'), base / 'edited.uspp')
                    self.assert_error('OUTPUT_EXISTS', lambda: project.save(source))
                with uspp.open(base / 'edited.uspp') as edited:
                    edited.save(base / 'again.uspp')
                with uspp.open(base / 'again.uspp') as project:
                    node = project.node(layer.id)
                    self.assertEqual((node.name, node['label'], node.opacity), ('Retouched', 'Retouched', .5))
                    self.assertEqual(node['added'], {'bytes': bytes(range(256)), 'large': 2**128 + 1, 'list': [1, None]})
                    self.assertIn('added', node)
                with zipfile.ZipFile(source) as before, zipfile.ZipFile(base / 'again.uspp') as after:
                    self.assertTrue(all(before.read(name) == after.read(name) for name in before.namelist() if name != 'manifest.json'))
                self.assertEqual(source.read_bytes(), original)

    def test_known_names_follow_the_stored_structure(self):
        for registry, code in ((False, 21), (True, 21), (True, 22)):
            with self.subTest(registry=registry, code=code), uspp.open(model_file(self.base, registry, code)) as project:
                material, = project.texture_sets
                stack, = material.stacks
                group, = stack.layers
                layer, future = group.layers
                self.assertEqual([material.name, group.name, layer.name, layer.enabled], ['Surface', 'Group', 'Ink', True])
                self.assertEqual(project.layers, [group, layer])
                self.assertEqual((stack.channels[0].channels, layer.mask, layer.blending), (['height'], None, None))
                self.assertEqual((future.kind, bytes(future['value']), future.known), ('unknown', b'\x00\xff123456', {}))
                uniform, bitmap, _ = layer.actions[0].sources
                self.assertEqual(uniform.channels, ['base_color', 'height', 40, 64])
                self.assertEqual((uniform.color, layer.actions[0].transform.scale), ([.25, .5, .75], [2, 2]))
                self.assertEqual([node.resource for node in project.references], ['resources/test.image'])
                self.assertEqual(project.asset(bitmap.resource).read(), b'not decoded')
                uniform.color = [0, 0, 1]
                self.assertEqual(uniform.known['color'], [0, 0, 1])
                self.assertIn('color', dir(uniform))

    def test_a_mistyped_name_is_an_error_and_not_a_silent_edit(self):
        with uspp.open(model_file(self.base)) as project:
            layer = project.layers[1]
            for action in (lambda: layer.opacty, lambda: setattr(layer, 'opacty', 1), lambda: setattr(layer, 'channels', 1),
                           lambda: setattr(project.texture_sets[0].stacks[0].layers[0].layers[0], 'mask', [])):
                with self.assertRaises(AttributeError):
                    action()
            with self.assertRaises(KeyError):
                layer['absent']
            with self.assertRaises(TypeError):
                layer['added'] = object()
            self.assertFalse(project.edited)

    def test_unknown_streams_are_listed_as_problems_and_stay_readable(self):
        with uspp.open(project_file(self.base, unknown=True)) as project:
            for _ in range(2):
                self.assertIn('FutureApplicationFeature', [node.type for node in project.nodes])
            self.assertEqual([(p.code, p.where['dataset']) for p in project.problems], [('HBO_UNSUPPORTED', 'unknown')])
            self.assertTrue(project.asset('unknown').read().endswith(b'unknown'))
            self.assert_error('HBO_UNSUPPORTED', lambda: project.node('unknown'))
            self.assert_error('NODE_MISSING', lambda: project.node('opaque'))
            self.assert_error('NODE_MISSING', lambda: project.node(project.root.id + '9'))
            self.assert_error('DATASET_MISSING', lambda: project.node('absent'))

    def test_opening_decodes_nothing_and_paths_reach_everything(self):
        with uspp.open(project_file(self.base)) as project:
            self.assertEqual(project._documents, {})
            points = project.root['layers'][0]['stroke']['points']
            self.assertEqual((len(points), points[-1]['position'][1]), (300, .25))
            stroke, = project.strokes
            self.assertEqual(stroke.points, points)

    def test_fields_stored_twice_need_their_position(self):
        raw = InlineFixture().build(('DataLayerColor', [('label', 16, b'one'), ('label', 16, b'two')]))
        source = archive_file(self.base, datasets={'paint/document.bin': dict(data_file='doc.bin')}, members={'doc.bin': raw})
        with uspp.open(source) as project:
            layer, = project.layers
            self.assertEqual(layer.names, ['label', 'label'])
            self.assert_error('FIELD_AMBIGUOUS', lambda: layer['label'])
            self.assert_error('FIELD_AMBIGUOUS', lambda: setattr(layer, 'name', 'x'))
            layer[1] = 'changed'
            project.save(self.base / 'edited.uspp')
        with uspp.open(self.base / 'edited.uspp') as project:
            self.assertEqual([project.root[0], project.root[1]], ['one', 'changed'])

    def test_edits_saved_by_field_name_are_still_applied_and_replaced(self):
        with uspp.open(project_file(self.base)) as project:
            identity = project.layers[0].id
            old = cbor2.dumps(dict(version=1, nodes={identity: {'label': 'By name', 'custom': 1}}))
            manifest = b'{"format_version": 2, "authored_document": {"version": 1, "edits": "document/edits.cbor"}}'
            project.archive.write(self.base / 'old.uspp', {'manifest.json': manifest, 'document/edits.cbor': old})
        with uspp.open(self.base / 'old.uspp') as project:
            layer = project.node(identity)
            self.assertEqual((layer.name, layer[0], layer['custom']), ('By name', 'By name', 1))
            layer.name = 'Changed again'
            project.save(self.base / 'again.uspp')
        with uspp.open(self.base / 'again.uspp') as project:
            self.assertEqual((project.layers[0].name, project.layers[0]['custom']), ('Changed again', 1))

    def test_unusable_edits_are_refused_when_opening_and_saving(self):
        saved = dict(version=1, edits='document/edits.cbor')
        for index, (descriptor, edits, code) in enumerate((
                (saved, b'\xff', 'EDITS_INVALID'), (saved, cbor2.dumps([1]), 'EDITS_INVALID'),
                (saved, cbor2.dumps(dict(version=1, nodes={'a': {-1: 0}})), 'EDITS_INVALID'),
                (saved, None, 'MEMBER_MISSING'), (dict(saved, version=2), b'', 'EDITS_UNSUPPORTED'))):
            source = archive_file(self.base, name=f'{index}.uspp', members={'document/edits.cbor': edits},
                                  manifest=dict(format_version=2, authored_document=descriptor))
            with self.subTest(index=index):
                self.assert_error(code, lambda: uspp.open(source))
                source.unlink()
        with uspp.open(project_file(self.base)) as project:
            deep = []
            for _ in range(100):
                deep = [deep]
            project.layers[0]['deep'] = deep
            self.assert_error('EDITS_INVALID', lambda: project.save(self.base / 'deep.uspp'))
            self.assertFalse((self.base / 'deep.uspp').exists())

    def test_cancelling_never_looks_like_an_empty_project(self):
        cancel = threading.Event()
        with uspp.open(project_file(self.base), cancel=cancel) as project:
            cancel.set()
            self.assert_error('CANCELLED', lambda: project.layers)
            self.assert_error('CANCELLED', lambda: list(project.nodes))
            cancel.clear()
            self.assertEqual(len(project.layers), 1)

    def test_spp_without_a_converter_explains_what_is_missing(self):
        self.assert_error('CONVERTER_MISSING', lambda: uspp.open('project.spp'))


if __name__ == "__main__":
    unittest.main()
