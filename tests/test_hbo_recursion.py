import io
from pathlib import Path
import struct
import sys
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader" / "spp_extractor"))

from lib.hbo_reserializer import runtime  # noqa: E402
from lib.hbo_reserializer.serializer import HBOSerializer  # noqa: E402


def _deep_registry_stream(depth):
    node = ("DeepNode", [("retained", 0x10, ("string", b"source value"))])
    for _ in range(depth):
        node = ("DeepNode", [("child", 0x12, ("object", node))])

    serializer = HBOSerializer(struct.pack("<III", 0x1B7C2FDD, 1, 91))
    dst = io.BytesIO()
    dst.write(struct.pack("<III", 0x1B7C2FDD, 1, 91))
    dst.write(struct.pack("<I", 0x12))
    dst.write(struct.pack("<I", 0))
    emitted = {}
    serializer._write_reg_object(dst, node, emitted, 0)
    data = bytearray(dst.getvalue())
    struct.pack_into("<I", data, 16, len(emitted))
    return bytes(data)


class HBORecursionTests(unittest.TestCase):
    def test_missing_target_values_are_not_invented_and_explicit_values_still_work(self):
        from lib.migration_profile import MigrationProfile
        from sdk.hbo_fixtures import InlineFixture, RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for source, target in (('registry', 'registry'), ('registry', 'inline'), ('inline', 'inline')):
            with self.subTest(source=source, target=target), mock.patch.multiple(runtime, **saved):
                raw = (InlineFixture() if source == 'inline' else RegistryFixture()).build(
                    ('Owner', [('uid', 12, struct.pack('<Q', 42))]))
                rule = dict(target_format=target, schema={'Owner': ['uid', 'value']},
                            required_fields={'Owner': ['value']})
                runtime.bind(MigrationProfile(rule, str(ROOT)))
                serializer = HBOSerializer(raw)
                for operation in (serializer.analyze_migration_losses, lambda: serializer.prune_and_reserialize([])):
                    with self.assertRaisesRegex(ValueError, 'No source value or explicit migration default for: Owner.value'):
                        operation()
                self.assertEqual(serializer.data, raw)
                # An observed schema member alone is not a mandatory-field contract.
                runtime.bind(MigrationProfile(dict(rule, required_fields={}), str(ROOT)))
                self.assertEqual(serializer.analyze_migration_losses(), ({}, {}))
                optional = serializer.prune_and_reserialize([])
                self.assertEqual([f[0] for f in HBOSerializer(optional).parse_root_object()[1]], ['uid'])
                runtime.bind(MigrationProfile(dict(rule, defaults={'Owner': {'value': ['s', b'explicit rule'.hex()]}}), str(ROOT)))
                self.assertEqual(serializer.analyze_migration_losses(), ({}, {}))
                output = serializer.prune_and_reserialize([])
                self.assertEqual(HBOSerializer(output).parse_root_object()[1][1],
                                 ('value', 16, ('string', b'explicit rule')))

    def test_shipped_baking_rule_preserves_existing_common_parameters(self):
        from lib.migration_profile import load
        from sdk.hbo_fixtures import RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        root = ('BakingMaterial', [
            ('definitions', 19, []), ('enabled', 10, b'\xff'), ('excludedUvTiles', 19, []),
            ('isUsed', 10, b'\xff'), ('materialParameters', 18, ('BakingCommonParameters', [
                ('commonParameters', 18, None), ('detailParameters', 18, None),
                ('uid', 12, struct.pack('<Q', 987654))])),
            ('materialUID', 12, struct.pack('<Q', 75)), ('uid', 12, struct.pack('<Q', 99))])
        with mock.patch.multiple(runtime, **saved):
            profile = load('v11_to_v10')
            self.assertNotIn('BakingCommonParameters', profile.blacklist)
            runtime.bind(profile)
            serializer = HBOSerializer(RegistryFixture().build(root))
            with mock.patch.object(HBOSerializer, '_default_field', side_effect=AssertionError('source value replaced')):
                output = serializer.prune_and_reserialize(profile.blacklist)
            rebuilt = HBOSerializer(output).parse_root_object()
            parameters = next(f[2][1] for f in rebuilt[1] if f[0] == 'materialParameters')
            self.assertEqual(parameters[0], 'BakingCommonParameters')
            self.assertEqual(next(f[2][2] for f in parameters[1] if f[0] == 'uid'), struct.pack('<Q', 987654))

    def test_recorded_smudge_requirement_blocks_only_its_missing_value(self):
        from lib.migration_profile import load
        from sdk.hbo_fixtures import InlineFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        with mock.patch.multiple(runtime, **saved):
            profile = load('v10_to_v9')
            runtime.bind(profile)
            raw = InlineFixture().build(('DataActionSmudge', [('uid', 12, struct.pack('<Q', 42))]))
            with self.assertRaisesRegex(ValueError, 'DataActionSmudge.projDuplicates'):
                HBOSerializer(raw).prune_and_reserialize(profile.blacklist)
            source = InlineFixture().build(('DataActionSmudge', [
                ('uid', 12, struct.pack('<Q', 42)), ('projDuplicates', 10, b'\x00')]))
            output = HBOSerializer(source).prune_and_reserialize(profile.blacklist)
            fields = HBOSerializer(output).parse_root_object()[1]
            self.assertEqual([f[0] for f in fields], ['projDuplicates', 'uid'])
            self.assertEqual(fields[0][2], ('primitive', 10, b'\x00'))

    def test_supported_source_fields_are_not_erased_and_replaced_with_sample_defaults(self):
        from lib.migration_profile import MigrationProfile
        from sdk.hbo_fixtures import RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        symmetry = ('DataSymmetry', [('enabled', 10, b'\x01')])
        root = ('Root', [('fill', 18, ('DataActionFill', [('symmetry', 18, symmetry)])),
                         ('stack', 18, ('DataMaterialStack', [('type', 9, struct.pack('<I', 7))]))])
        for target in ('registry', 'inline'):
            with self.subTest(target=target), mock.patch.multiple(runtime, **saved):
                profile = MigrationProfile(dict(target_format=target,
                    schema={'Root': ['fill', 'stack'], 'DataActionFill': ['symmetry'],
                            'DataSymmetry': ['enabled'], 'DataMaterialStack': ['type']},
                    defaults={'DataActionFill': {'symmetry': ['o', 'DataSymmetry', [['enabled', ['p', 10, '00']]]]},
                              'DataMaterialStack': {'type': ['p', 9, '00000000']}}), str(ROOT))
                runtime.bind(profile)
                with mock.patch.object(HBOSerializer, '_default_field', side_effect=AssertionError('source field was discarded')):
                    output = HBOSerializer(RegistryFixture().build(root)).prune_and_reserialize([])
                rebuilt = HBOSerializer(output).parse_root_object()
                fields = {f[0]: f[2][1] for f in rebuilt[1]}
                self.assertEqual(fields['fill'][1][0][2], ('object', ('DataSymmetry', [('enabled', 10, ('primitive', 10, b'\x01'))])))
                self.assertEqual(int.from_bytes(fields['stack'][1][0][2][2], 'little'), 7)

    def test_cardinality_report_distinguishes_representation_changes_from_discarded_objects(self):
        from lib.migration_profile import MigrationProfile
        from lib.lossiness import cardinality_loss_report
        from sdk.hbo_fixtures import InlineFixture, RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for source, target in (('registry', 'registry'), ('registry', 'inline'), ('inline', 'inline')):
            for count in (0, 1, 2, 3):
                with self.subTest(source=source, target=target, count=count), mock.patch.multiple(runtime, **saved):
                    items = [('Item', [('name', 16, bytes([65 + i]))]) for i in range(count)]
                    array = [(18, item) for item in items] if source == 'inline' else items
                    raw = (InlineFixture() if source == 'inline' else RegistryFixture()).build(
                        ('Owner', [('items', 19, array)]))
                    runtime.bind(MigrationProfile(dict(target_format=target,
                        field_rekind={'Owner.items': 'object'}), str(ROOT)))
                    serializer = HBOSerializer(raw)
                    with mock.patch.object(HBOSerializer, '_write_v10_value', side_effect=AssertionError('final encoding')), \
                            mock.patch.object(HBOSerializer, '_write_reg_object', side_effect=AssertionError('final encoding')):
                        planned, projection = serializer.analyze_migration_losses('paint/custom.bin')
                    self.assertEqual(projection, {})
                    self.assertEqual(dict(planned), {'Owner.items': count - 1} if count > 1 else {})
                    messages = cardinality_loss_report(planned, 'paint/custom.bin')
                    self.assertEqual(bool(messages), count > 1)
                    if messages:
                        self.assertIn(f'discards {count - 1} additional object(s)', messages[0])
                        self.assertIn('paint/custom.bin: Owner.items', messages[0])
                    output = serializer.prune_and_reserialize([])
                    self.assertEqual(serializer.cardinality_losses, planned)
                    child = HBOSerializer(output).parse_root_object()[1][0][2]
                    self.assertEqual(child[0], 'object')
                    if count:
                        self.assertEqual(child[1], ('Item', [('name', 16, ('string', b'A'))]))
                    else:
                        self.assertFalse(child[1][1])

    def test_cardinality_analysis_follows_real_ordered_steps_and_restores_runtime(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        raw = RegistryFixture().build(('Owner', [('items', 19, [
            ('Item', [('name', 16, b'A')]), ('Item', [('name', 16, b'B')])])]))
        for intermediate in ('registry', 'inline'):
            with self.subTest(intermediate=intermediate), mock.patch.multiple(runtime, **saved):
                profile = _compose([
                    MigrationProfile(dict(target_format=intermediate, type_rename={'Owner': 'Middle'},
                        field_rename={'Owner.items': 'renamed'}), str(ROOT)),
                    MigrationProfile(dict(target_format='inline', field_rekind={'Middle.renamed': 'object'}), str(ROOT)),
                ])
                runtime.bind(profile)
                serializer = HBOSerializer(raw)
                planned, projection = serializer.analyze_migration_losses('paint/source.bin')
                self.assertEqual(projection, {})
                self.assertEqual(dict(planned), {'Middle.renamed': 1})
                self.assertIs(runtime.PROFILE, profile)
                output = serializer.prune_and_reserialize([])
                self.assertEqual(serializer.cardinality_losses, planned)
                self.assertEqual(HBOSerializer(output).parse_root_object()[0], 'Middle')
                self.assertIs(runtime.PROFILE, profile)

        with mock.patch.multiple(runtime, **saved):
            profile = _compose([
                MigrationProfile(dict(target_format='unsupported'), str(ROOT)),
                MigrationProfile(dict(target_format='inline', field_rekind={'Owner.items': 'object'}), str(ROOT)),
            ])
            runtime.bind(profile)
            with self.assertRaisesRegex(ValueError, 'Unsupported HBO migration'):
                HBOSerializer(raw).analyze_migration_losses()
            self.assertIs(runtime.PROFILE, profile)

    def test_cardinality_analysis_skips_profiles_without_a_lossy_container_rule(self):
        from lib.migration_profile import MigrationProfile
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        with mock.patch.multiple(runtime, **saved):
            runtime.bind(MigrationProfile(dict(field_rekind={'Owner.item': 'array'}), str(ROOT)))
            with mock.patch.object(HBOSerializer, '_migrate_root', side_effect=AssertionError('unneeded analysis')):
                self.assertEqual(HBOSerializer(struct.pack('<III', 0x1B7C2FDD, 1, 91)).analyze_migration_losses(), ({}, {}))

    def test_array_to_object_requires_actual_object_values(self):
        from lib.migration_profile import MigrationProfile
        from sdk.hbo_fixtures import InlineFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        with mock.patch.multiple(runtime, **saved):
            runtime.bind(MigrationProfile(dict(target_format='inline', field_rekind={'Owner.items': 'object'}), str(ROOT)))
            raw = InlineFixture().build(('Owner', [('items', 19, [(5, struct.pack('<I', 12345))])]))
            serializer = HBOSerializer(raw)
            for operation in (serializer.analyze_migration_losses, lambda: serializer.prune_and_reserialize([])):
                with self.assertRaisesRegex(ValueError, 'expected an object array'):
                    operation()

    def test_projection_reports_actual_source_fields_and_honors_empty_schemas(self):
        from lib.migration_profile import MigrationProfile
        from lib.lossiness import projection_loss_report
        from sdk.hbo_fixtures import InlineFixture, RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        original = ('DataChannel', [('uid', 12, struct.pack('<Q', 42)), ('type', 9, struct.pack('<I', 7))])
        for source, target in (('registry', 'registry'), ('registry', 'inline'), ('inline', 'inline')):
            for schema in ({}, {'DataChannel': ['uid', 'type']}, {'DataChannel': ['type']}, {'DataChannel': []}):
                with self.subTest(source=source, target=target, schema=schema), mock.patch.multiple(runtime, **saved):
                    source_root = original if source == 'registry' else ('DataChannel', [
                        original[1][0], ('type', 9, struct.pack('<Q', 7))])
                    raw = (InlineFixture() if source == 'inline' else RegistryFixture()).build(source_root)
                    runtime.bind(MigrationProfile(dict(target_format=target, schema=schema), str(ROOT)))
                    serializer = HBOSerializer(raw)
                    with mock.patch.object(HBOSerializer, '_write_v10_value', side_effect=AssertionError('final encoding')), \
                            mock.patch.object(HBOSerializer, '_write_reg_object', side_effect=AssertionError('final encoding')):
                        cardinality, projection = serializer.analyze_migration_losses('paint/custom.bin')
                    self.assertEqual(cardinality, {})
                    expected_fields = schema.get('DataChannel', ['uid', 'type'])
                    expected_loss = {f'DataChannel.{name}': 1 for name in ('uid', 'type') if name not in expected_fields}
                    self.assertEqual(projection, expected_loss)
                    report = projection_loss_report(projection, 'paint/custom.bin')
                    self.assertEqual(len(report), len(expected_loss))
                    if report:
                        self.assertIn('paint/custom.bin: DataChannel.', report[0])
                    output = serializer.prune_and_reserialize([])
                    self.assertEqual(serializer.projection_losses, projection)
                    root = HBOSerializer(output).parse_root_object()
                    self.assertEqual(root[0], 'DataChannel')
                    self.assertEqual([f[0] for f in root[1]], expected_fields)

    def test_projection_tracks_source_and_synthetic_instances_across_real_steps(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        # The same field/type occurs in source, generated subtrees and repeated arrays.
        item = ('Item', [('value', 16, b'actual source')])
        default_item = ['o', 'Item', [['value', ['s', '73616d706c65']]]]
        raw = RegistryFixture().build(('Owner', [
            ('actual', 18, item), ('repeated', 19, [item, item]),
            ('duplicate', 16, b'first'), ('duplicate', 16, b'second')]))
        for intermediate in ('registry', 'inline'):
            with self.subTest(intermediate=intermediate), mock.patch.multiple(runtime, **saved):
                first = MigrationProfile(dict(target_format=intermediate,
                    type_rename={'Owner': 'Middle'}, field_rename={'Owner.actual': 'kept'},
                    dataset_renames={'paint/source.bin': 'paint/middle.bin'},
                    schema={'Middle': ['kept', 'repeated', 'duplicate', 'generated', 'defaultArray']},
                    defaults={'Middle': {
                        'generated': default_item,
                        'defaultArray': ['a', [default_item, default_item]]}
                    }), str(ROOT))
                second = MigrationProfile(dict(target_format='inline',
                    type_rename={'Middle': 'Final'}, field_rename={'Middle.kept': 'renamed'},
                    field_rekind={'Middle.defaultArray': 'object'},
                    schema={'Final': ['renamed', 'repeated', 'generated', 'defaultArray'], 'Item': []}), str(ROOT))
                profile = _compose([first, second])
                runtime.bind(profile)
                serializer = HBOSerializer(raw)
                cardinality, projection = serializer.analyze_migration_losses('paint/source.bin')
                self.assertEqual(cardinality, {})
                self.assertEqual(projection, {'Item.value': 3, 'Final.duplicate': 2})
                self.assertIs(runtime.PROFILE, profile)
                output = serializer.prune_and_reserialize([], dataset_path='paint/source.bin')
                self.assertEqual(serializer.projection_losses, projection)
                self.assertIs(runtime.PROFILE, profile)
                root = HBOSerializer(output).parse_root_object()
                self.assertEqual(root[0], 'Final')
                self.assertEqual([f[0] for f in root[1]], ['renamed', 'repeated', 'generated', 'defaultArray'])

    def test_projection_does_not_invent_losses_for_compatibility_additions(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for intermediate in ('registry', 'inline'):
            with self.subTest(intermediate=intermediate), mock.patch.multiple(runtime, **saved):
                raw = RegistryFixture().build(('DataMaterial', [('uid', 12, struct.pack('<Q', 42))]))
                profile = _compose([
                    MigrationProfile(dict(target_format=intermediate,
                        schema={'DataMaterial': ['uid', 'additionalMaps']}), str(ROOT)),
                    MigrationProfile(dict(target_format='inline', schema={'DataMaterial': []}), str(ROOT)),
                ])
                runtime.bind(profile)
                serializer = HBOSerializer(raw)
                _cardinality, projection = serializer.analyze_migration_losses()
                self.assertEqual(projection, {'DataMaterial.uid': 1})
                output = serializer.prune_and_reserialize([])
                self.assertEqual(serializer.projection_losses, projection)
                self.assertEqual(HBOSerializer(output).parse_root_object(), ('DataMaterial', []))

    def test_projection_counts_moved_source_values(self):
        from lib.migration_profile import MigrationProfile
        from sdk.hbo_fixtures import RegistryFixture
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        examples = [
            ('registry', ('DataStackActions', [('actions', 19, [('Item', [('name', 16, b'source')])])]),
             {'DataStackActions.items': 1}),
            ('inline', ('DataSourceText', [('resolutionOverride', 18, ('DataResolutionOverride', [
                ('mode', 9, struct.pack('<I', 1)), ('manualValue', 9, struct.pack('<I', 2048))]))]),
             {'DataSourceText.resolutionOverride': 1, 'DataSourceText.manualResolutionOverride': 1}),
            ('inline', ('DataActionFilterLevels', [('gamma', 5, struct.pack('<f', 0.5))]),
             {'DataActionFilterLevels.levels': 1}),
            ('inline', ('DataActionStencil', [('stencilMatrix', 14, bytes(64))]),
             {'DataActionPaintProj.projMatrix': 1}),
        ]
        for target, root, expected in examples:
            with self.subTest(type=root[0]), mock.patch.multiple(runtime, **saved):
                runtime.bind(MigrationProfile(dict(target_format=target,
                    schema={root[0]: [], 'DataActionPaintProj': []}), str(ROOT)))
                serializer = HBOSerializer(RegistryFixture().build(root))
                self.assertEqual(serializer.analyze_migration_losses(), ({}, expected))
                serializer.prune_and_reserialize([])
                self.assertEqual(serializer.projection_losses, expected)

    def test_shared_inline_reader_rejects_truncated_values_before_normalizing(self):
        from lib import hbo_decode
        from sdk.hbo_fixtures import InlineFixture
        examples = [
            ('Root', [('value', 5, struct.pack('<I', 12345))]),
            ('Root', [('value', 16, b'opaque string')]),
            ('Root', [('value', 19, [(5, struct.pack('<I', 12345))])]),
            ('Root', [('value', 19, [(16, b'opaque string')])]),
            ('Root', [('value', 18, ('Child', [('nested', 5, struct.pack('<I', 12345))]))]),
        ]
        for root in examples:
            with self.subTest(root=root):
                raw = InlineFixture().build(root)
                original = HBOSerializer(raw).parse_root_object()
                with mock.patch.object(HBOSerializer, 'parse_root_object', return_value=original) as reader:
                    canonical = hbo_decode.decode(raw)[0]
                reader.assert_called_once()
                self.assertEqual(canonical[0], 'Root')
                for decode in (lambda data: HBOSerializer(data).parse_root_object(), hbo_decode.decode_inline):
                    with self.assertRaisesRegex(ValueError, 'Unexpected EOF'):
                        decode(raw[:-1])

    def test_fill_bitmap_migration_preserves_existing_appearance_settings(self):
        from lib.migration_profile import MigrationProfile
        from sdk.hbo_fixtures import RegistryFixture
        matrix = struct.pack('<16f', 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 4, 5, 0, 1)
        source = ('DataSourceBitmap', [
            ('channelTypes', 12, struct.pack('<Q', 128)),
            ('opacity', 5, struct.pack('<f', 0.25)),
            ('color', 7, struct.pack('<3f', 0.1, 0.2, 0.3)),
        ])
        bitmap = ('DataActionFillBitmap', [
            ('matrix', 14, matrix), ('filtering', 9, struct.pack('<I', 2)),
            ('addressing', 9, struct.pack('<I', 3)), ('enabled', 10, b'\x00'),
            ('channelTypes', 12, struct.pack('<Q', 128)), ('sources', 19, [source]),
        ])
        raw = RegistryFixture().build(('DataActionFill', [('items', 19, [bitmap])]))
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for target in ('registry', 'inline'):
            with self.subTest(target=target), mock.patch.multiple(runtime, **saved):
                runtime.bind(MigrationProfile(dict(target_format=target), str(ROOT)))
                output = HBOSerializer(raw).prune_and_reserialize([])
                root = HBOSerializer(output).parse_root_object()
                fields = {f[0]: f[2] for f in root[1][0][2][1][1][0][1][1]}
                self.assertEqual(fields['matrix'][2], matrix)
                self.assertEqual(fields['enabled'][2], b'\x00')
                self.assertEqual(int.from_bytes(fields['filtering'][2], 'little'), 2)
                self.assertEqual(int.from_bytes(fields['addressing'][2], 'little'), 3)
                self.assertEqual(int.from_bytes(fields['channelTypes'][2], 'little'), 128)
                rebuilt_source = fields['sources'][1][1][0][1]
                self.assertEqual(rebuilt_source[0], source[0])
                source_fields = {f[0]: f[2] for f in rebuilt_source[1]}
                self.assertEqual(source_fields['opacity'][2], source[1][1][2])
                self.assertEqual(source_fields['color'][2], source[1][2][2])
                self.assertEqual(int.from_bytes(source_fields['channelTypes'][2], 'little'), 128)

    def test_profile_chain_preserves_ordered_renames_types_primitives_and_projection(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        cases = [
            (("Root", [("a", 10, b"\x01")]),
             dict(field_rename={"Root.a": "b"}, schema={"Root": ["b"]}),
             dict(field_rename={"Root.b": "c"}, schema={"Root": ["c"]}),
             ("Root", [("c", 10, ("primitive", 10, b"\x01"))])),
            (("Start", [("value", 9, struct.pack("<I", 3))]),
             dict(type_rename={"Start": "Middle"}, schema={"Middle": ["value"]}),
             dict(field_retype={"Middle.value": 10}, schema={"Middle": ["value"]}),
             ("Middle", [("value", 10, ("primitive", 10, b"\x03"))])),
            (("Root", [("value", 22, b"\x01" + bytes(15))]),
             dict(primitive_retype={"22": 12}, schema={"Root": ["value"]}),
             dict(primitive_retype={"12": 5}, schema={"Root": ["value"]}),
             ("Root", [("value", 5, ("primitive", 5, b"\x01\x00\x00\x00"))])),
        ]
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for root, first, second, expected in cases:
            for intermediate in ("registry", "inline"):
                # Changing type-width 9 to 10 after inline encoding is still tested
                # by the actual intermediate parser rather than a merged field map.
                with self.subTest(root=root[0], intermediate=intermediate), mock.patch.multiple(runtime, **saved):
                    first_profile = MigrationProfile(dict(source_format="registry", target_format=intermediate,
                                                          target_max_data_version=89, **first), str(ROOT))
                    second_profile = MigrationProfile(dict(source_format=intermediate, target_format="inline",
                                                           target_max_data_version=81, **second), str(ROOT))
                    profile = _compose([first_profile, second_profile])
                    runtime.bind(profile)
                    serializer = HBOSerializer(RegistryFixture().build(root))
                    output = serializer.prune_and_reserialize(profile.blacklist, dataset_path="test.bin")
                    self.assertEqual(HBOSerializer(output).parse_root_object(), expected)
                    self.assertEqual(struct.unpack_from("<III", output), (0x1B7C2FDD, 0, 81))
                    self.assertIs(runtime.PROFILE, profile)

    def test_later_profile_failure_restores_selected_runtime(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        profile = _compose([
            MigrationProfile(dict(target_format="registry", field_rename={"Root.a": "b"}), str(ROOT)),
            MigrationProfile(dict(target_format="unsupported"), str(ROOT)),
        ])
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        with mock.patch.multiple(runtime, **saved):
            runtime.bind(profile)
            with self.assertRaisesRegex(ValueError, "Unsupported HBO migration"):
                HBOSerializer(RegistryFixture().build(("Root", [("a", 10, b"\x01")]))).prune_and_reserialize([])
            self.assertIs(runtime.PROFILE, profile)
            self.assertEqual(runtime.FIELD_RENAME, profile.field_rename)

    def test_intermediate_primitive_width_comes_from_its_native_encoding(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        original = struct.pack('<Q', 0x123456789ABCDEF0)
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for intermediate in ('registry', 'inline'):
            with self.subTest(intermediate=intermediate), mock.patch.multiple(runtime, **saved):
                profile = _compose([
                    MigrationProfile(dict(target_format=intermediate, primitive_retype={'12': 9}), str(ROOT)),
                    MigrationProfile(dict(target_format='inline', primitive_retype={'9': 12}), str(ROOT)),
                ])
                runtime.bind(profile)
                raw = RegistryFixture().build(('Root', [('value', 12, original)]))
                output = HBOSerializer(raw).prune_and_reserialize([])
                value = HBOSerializer(output).parse_root_object()[1][0][2]
                expected = original if intermediate == 'inline' else original[:4] + bytes(4)
                self.assertEqual(value, ('primitive', 12, expected))
        with mock.patch.multiple(runtime, **saved):
            runtime.bind(MigrationProfile(dict(target_format='inline', primitive_retype={'12': 254}), str(ROOT)))
            raw = RegistryFixture().build(('Root', [('value', 12, original)]))
            with self.assertRaisesRegex(ValueError, 'Unknown target primitive width'):
                HBOSerializer(raw).prune_and_reserialize([])

    def test_profile_chain_applies_captured_pixels_only_once(self):
        from lib.migration_profile import MigrationProfile, _compose
        from sdk.hbo_fixtures import RegistryFixture
        profile = _compose([MigrationProfile(dict(target_format="registry"), str(ROOT)),
                            MigrationProfile(dict(target_format="inline"), str(ROOT))])
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        def replace(root, *args, **kwargs):
            return (root[0], [("captured", 10, ("primitive", 10, b"\x01"))]), {"full_stacks_replaced": 1}
        with mock.patch.multiple(runtime, **saved), \
                mock.patch("lib.hbo_reserializer._raster_replace.apply_raster_replacements", side_effect=replace) as captured:
            runtime.bind(profile)
            serializer = HBOSerializer(RegistryFixture().build(("Root", [])))
            output = serializer.prune_and_reserialize([], raster_replacements={"requested": []},
                                                      raster_requests=[{"id": "requested"}])
            captured.assert_called_once()
            self.assertEqual(serializer.raster_stats, {"full_stacks_replaced": 1})
            self.assertEqual(HBOSerializer(output).parse_root_object()[1][0][0], "captured")

    def test_opaque_strings_do_not_seed_types_or_trigger_definition_searches(self):
        from sdk.hbo_fixtures import RegistryFixture
        fake = struct.pack('<II', 0xFFFFFFFF, 8) + b'FakeType' + struct.pack('<I', 0)
        opaque = fake * 12000
        class CountedBytes(bytes):
            searches = 0
            def find(self, *args):
                self.searches += 1
                return super().find(*args)
        raw = CountedBytes(RegistryFixture().build(('ActualRoot', [('opaque', 16, opaque)])))
        serializer = HBOSerializer(raw)
        root = serializer.parse_root_object()
        self.assertEqual(root, ('ActualRoot', [('opaque', 16, ('string', opaque))]))
        self.assertEqual(set(serializer.type_map), {'ActualRoot'})
        self.assertEqual(raw.searches, 0)

    def test_invalid_type_reference_cannot_resolve_a_definition_inside_a_string(self):
        from sdk.hbo_fixtures import RegistryFixture
        fake = struct.pack('<II', 0xFFFFFFFF, 8) + b'FakeType' + struct.pack('<I', 0)
        raw = RegistryFixture().build(('ActualRoot', [('opaque', 16, fake), ('child', 18, ('Child', []))]))
        child_definition = struct.pack('<II', 0xFFFFFFFF, 5) + b'Child' + struct.pack('<I', 0)
        offset = raw.index(child_definition)
        # Reference 1 was never defined by the actual frames; only opaque bytes resemble it.
        raw = raw[:offset] + struct.pack('<I', 1)
        with self.assertRaisesRegex(ValueError, 'Type index out of range: 1'):
            HBOSerializer(raw).parse_root_object()

    def test_requested_array_bounds_reach_all_primary_transcoders_and_nested_readers(self):
        from sdk.hbo_fixtures import InlineFixture, RegistryFixture
        from lib.migration_profile import MigrationProfile
        children = [('Child', [('value', 16, b'one')]), ('Child', [('value', 16, b'two')])]
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        for fixture in (InlineFixture, RegistryFixture):
            for tag in (17, 19):
                values = [(18, child) for child in children] if fixture is InlineFixture else children
                root = ('Root', [('subtree', 18, ('Container', [('items', tag, values)]))])
                source = fixture().build(root)
                targets = ('inline',) if fixture is InlineFixture else ('inline', 'registry')
                for target in targets:
                    with self.subTest(source=fixture.__name__, tag=tag, target=target), \
                            mock.patch.multiple(runtime, **saved):
                        runtime.bind(MigrationProfile({'target_format': target}, str(ROOT)))
                        serializer = HBOSerializer(source)
                        with self.assertRaisesRegex(ValueError, 'count 2 exceeds limit 1'):
                            serializer.parse_root_object(max_array_items=1)
                        with self.assertRaisesRegex(ValueError, 'count 2 exceeds limit 1'):
                            serializer.prune_and_reserialize([], data_version=81, max_array_items=1)
                        with mock.patch.object(HBOSerializer, 'MAX_ARRAY_ITEMS', 1):
                            with self.assertRaisesRegex(ValueError, 'count 2 exceeds limit 1'):
                                serializer.parse_root_object()
                        output = serializer.prune_and_reserialize([], data_version=81, max_array_items=2)
                        parsed = HBOSerializer(output).parse_root_object()
                        items = parsed[1][0][2][1][1][0][2][1][1]
                        self.assertEqual(len(items), 2)
                        self.assertEqual([item[1][1][0][2][1] for item in items], [b'one', b'two'])
                        self.assertEqual(serializer.parse_root_object()[0], 'Root')

    def test_existing_copy_on_write_self_checks(self):
        from lib.hbo_reserializer import test_cow
        for check in (test_cow.test_narrow_identity_and_change, test_cow.test_project_identity_and_reorder,
                      test_cow.test_color_management_registry_gate):
            with self.subTest(check=check.__name__), \
                    mock.patch.multiple(test_cow.runtime, PRIMITIVE_RETYPE=test_cow.runtime.PRIMITIVE_RETYPE,
                                        V10_SCHEMA=test_cow.runtime.V10_SCHEMA, SCHEMA_DEFAULTS=test_cow.runtime.SCHEMA_DEFAULTS):
                check()

    def test_unknown_inline_width_is_not_treated_as_an_empty_primitive(self):
        from lib.hbo_decode import UnknownPrimitive
        from sdk.hbo_fixtures import InlineFixture
        for code, value in ((254, b"unknown"), (19, [(254, b"unknown")])):
            with self.subTest(code=code):
                raw = InlineFixture().build(("UnknownType", [("payload", code, value)]))
                with self.assertRaises(UnknownPrimitive) as caught:
                    HBOSerializer(raw).prune_and_reserialize([], data_version=81)
                self.assertEqual(caught.exception.code, 254)

    def test_malformed_stream_cannot_become_a_successful_target_header(self):
        for framing in (0, 1, 2):
            with self.subTest(framing=framing):
                raw = struct.pack("<III", 0x1B7C2FDD, framing, 91)
                with self.assertRaises((ValueError, IndexError, struct.error)):
                    HBOSerializer(raw).prune_and_reserialize([], data_version=81)

    def test_object_ids_do_not_erase_masks_or_uv_grids(self):
        for uid in (25, 27, 125, 127, 137, 152, 200, 999):
            for name, field in (("DataStackActions", "maskActions"),
                                ("DataSourceUniform", "uvGrid"), ("DataTweakFloat", "uvGrid")):
                with self.subTest(uid=uid, name=name):
                    serializer = HBOSerializer(struct.pack("<III", 0x1B7C2FDD, 0, 81))
                    value = ("object", ("RetainedContent", []))
                    fields = [("uid", 12, ("primitive", 12, struct.pack("<Q", uid))), (field, 18, value)]
                    name, transformed = serializer._apply_downgrade_transforms(name, fields)
                    self.assertEqual(next(f[2] for f in transformed if f[0] == field), value)
                    output = io.BytesIO(struct.pack("<III", 0x1B7C2FDD, 0, 81))
                    output.seek(0, 2)
                    serializer._write_v10_value(output, ("object", (name, transformed)), 0)
                    raw = serializer._patch_v10_root_length(output.getvalue())
                    decoded = HBOSerializer(raw)._parse_inline_native()
                    self.assertEqual(next(f[2] for f in decoded[1] if f[0] == field), value)

    def test_registry_transcode_handles_document_beyond_old_depth_limit(self):
        source = _deep_registry_stream(30)
        serializer = HBOSerializer(source)
        root = serializer.parse_root_object()
        converted = serializer.prune_and_reserialize([], data_version=81)

        self.assertEqual(root[0], "DeepNode")
        self.assertGreater(len(converted), 12)
        self.assertEqual(struct.unpack("<III", converted[:12]), (0x1B7C2FDD, 0, 81))
        result = HBOSerializer(converted).parse_root_object()
        for _ in range(30):
            result = result[1][0][2][1]
        self.assertEqual(result[1], [("retained", 0x10, ("string", b"source value"))])


if __name__ == "__main__":
    unittest.main()
