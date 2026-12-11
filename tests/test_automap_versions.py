"""Mapper evidence and saved revisions use the actual conversion contracts."""
import argparse
import contextlib
import importlib.util
import io
from pathlib import Path
import tempfile
import sys
import unittest
from unittest import mock
import struct

import h5py
import numpy as np
from sdk.hbo_fixtures import InlineFixture, RegistryFixture


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'spp_downgrader/debug'))
SPEC = importlib.util.spec_from_file_location(
    "uspp_automap", ROOT / "spp_downgrader" / "debug" / "automap.py"
)
automap = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(automap)


class AutomapVersionTests(unittest.TestCase):
    def test_mapping_decisions_include_the_actual_target_proposal(self):
        first = dict(kind='FIELD_RENAME', action='field_rename', confidence='MEDIUM',
                     src_type='Type', field_name='old', tgt_field='first', src_fieldset=['old', 'value'])
        second = dict(first, tgt_field='second')
        store = automap.DS.record({}, first, 'field_rename',
                                 dict(type='Type', **{'from': 'old', 'to': 'first'}),
                                 'test', '2026-11-06')
        self.assertIsNotNone(automap.DS.resolve(store, first))
        self.assertIsNone(automap.DS.resolve(store, second))
        self.assertEqual(automap.DS.signature(first), automap.DS.signature(
            dict(first, path='another/array/42', src_fieldset=['value', 'old'])))
        for key, value in (('to_code', 12), ('to_kind', 'object'), ('op', 'enum_to_bitmask'),
                           ('mapping', {'old': 'other'})):
            self.assertNotEqual(automap.DS.signature(first), automap.DS.signature(dict(first, **{key: value})))

    def test_confidence_and_saved_keep_precede_all_conversion_dispatch(self):
        proposals = [
            dict(action='type_rename', tgt_type='Other'),
            dict(action='blacklist_type'),
            dict(action='field_retype', from_code=5, to_code=9),
            dict(action='field_rekind', to_kind='object'),
            dict(action='field_value_transform', op='enum_to_bitmask', to_code=21),
        ]
        for proposal in proposals:
            diff = dict(kind='test', src_type='Type', field_name='value', **proposal)
            for confidence in ('HIGH', 'MEDIUM', 'LOW'):
                with self.subTest(action=diff['action'], confidence=confidence):
                    diff['confidence'] = confidence
                    store = automap.DS.record({}, diff, 'keep', None, 'test', '2026-11-06')
                    with mock.patch.object(automap, '_commit') as commit, \
                            mock.patch.object(automap, '_prompt') as prompt:
                        automap._apply(diff, {}, store, argparse.Namespace(non_interactive=False), '', [])
                    commit.assert_not_called()
                    prompt.assert_not_called()
                    todos = []
                    with mock.patch.object(automap, '_commit') as commit:
                        automap._apply(diff, {}, {}, argparse.Namespace(non_interactive=True), '', todos)
                    self.assertEqual(commit.call_count, int(confidence == 'HIGH'))
                    self.assertEqual(len(todos), int(confidence != 'HIGH'))

    def test_uncertain_retype_requires_a_decision_and_confirmation_is_reused(self):
        src = ('Type', [('value', ('primitive', 5, struct.pack('<I', 1)))])
        tgt = ('Type', [('value', ('primitive', 9, struct.pack('<I', 7)))])
        diff = next(d for d in automap.D.diff(src, tgt) if d['action'] == 'field_retype')
        self.assertEqual(diff['confidence'], 'MEDIUM')
        profile, store = {'field_retype': {}}, {}
        with mock.patch.object(automap, '_prompt', return_value=('field_retype', 9)) as prompt:
            automap._apply(diff, profile, store, argparse.Namespace(non_interactive=False), '', [])
        prompt.assert_called_once()
        self.assertEqual(profile['field_retype'], {'Type.value': 9})
        profile['field_retype'].clear()
        automap._apply(diff, profile, store, argparse.Namespace(non_interactive=True), '', [])
        self.assertEqual(profile['field_retype'], {'Type.value': 9})

    def test_unpaired_primitive_changes_do_not_gain_high_confidence(self):
        source = ('Root', [('old', ('object', ('Type', [
            ('value', ('primitive', 5, struct.pack('<I', 1)))])))])
        target = ('Root', [('new', ('object', ('Type', [
            ('value', ('primitive', 9, struct.pack('<I', 7)))])))])
        difference = next(d for d in automap.D.diff(source, target) if d['action'] == 'field_retype')
        self.assertEqual(difference['confidence'], 'MEDIUM')

    def test_dry_run_writes_neither_primitives_nor_directories(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            table = root / 'primitive_sizes.json'
            table.write_text('{"registry":{"9":4}}', encoding='utf-8')
            before = table.read_bytes()
            with mock.patch.object(automap, 'DEF_PROFILES', str(root)), \
                    mock.patch.object(sys, 'argv', ['automap', '--dry-run', '--register-primitive', '77=4']), \
                    contextlib.redirect_stdout(io.StringIO()):
                automap.main()
            self.assertEqual(table.read_bytes(), before)
            args = argparse.Namespace(out_profiles=str(root / 'profiles'), out_schema=str(root / 'schema'),
                                      overwrite=True, dry_run=True)
            with mock.patch.object(automap.DS, 'save') as save, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(automap.write_outputs({}, {}, '12.1', '12', {}, args), [])
            save.assert_not_called()
            self.assertFalse((root / 'profiles').exists())
            self.assertFalse((root / 'schema').exists())

    def test_all_target_observations_reach_output_without_sample_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, target = root / 'source.spp', root / 'target.spp'
            values = [('Type', [('first', 10, b'\x01'), ('last', 10, b'\x00')]),
                      ('Type', [('first', 10, b'\x01'), ('second', 5, struct.pack('<I', 12345)),
                                ('last', 10, b'\x00')])]
            for path in (source, target):
                with h5py.File(path, 'w') as native:
                    for index, node in enumerate(values):
                        native.create_dataset(f'stream{index}', data=np.frombuffer(RegistryFixture().build(node), dtype='u1'))
            args = argparse.Namespace(vfrom='12.1', vto='12', print_diffs=False, non_interactive=True,
                                      out_profiles=str(root / 'profiles'), out_schema=str(root / 'schema'),
                                      overwrite=True, dry_run=False)
            args_schema = root / 'schema'
            args_schema.mkdir()
            old_defaults = args_schema / 'v12_defaults.json'
            old_defaults.write_text('{"keep":"existing reviewed file"}', encoding='utf-8')
            before = old_defaults.read_bytes()
            with mock.patch.object(automap.DS, 'load', return_value={}), \
                    mock.patch.object(automap.DS, 'save'), contextlib.redirect_stdout(io.StringIO()):
                automap.run_pair(str(source), str(target), args, '')
            import json
            schema = json.loads((args_schema / 'v12_schema.json').read_text())
            self.assertEqual(schema['Type'], ['first', 'second', 'last'])
            profile = json.loads((root / 'profiles/v12.1_to_v12.json').read_text())
            self.assertNotIn('defaults_file', profile)
            self.assertNotIn('defaults', profile)
            self.assertEqual(old_defaults.read_bytes(), before)

    def test_conflicting_target_order_does_not_partly_merge_observations(self):
        schema = {'Type': ['a', 'b']}
        with self.assertRaisesRegex(ValueError, 'Conflicting observed member order for Type'):
            automap._merge_schema(schema, {'Other': ['new'], 'Type': ['b', 'a']})
        self.assertEqual(schema, {'Type': ['a', 'b']})

    def test_failed_schema_sample_contributes_no_members_orders_or_version(self):
        import build_profile
        import extract_v10_schema
        saved_members, saved_orders = build_profile.members, build_profile.order_samples
        self.addCleanup(setattr, build_profile, 'members', saved_members)
        self.addCleanup(setattr, build_profile, 'order_samples', saved_orders)
        import collections
        build_profile.members = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
        build_profile.order_samples = collections.defaultdict(list)
        valid = InlineFixture().build(('Type', [('value', 5, struct.pack('<I', 12345))]))
        invalid = InlineFixture().build(('Bad', [('partial', 10, b'\x01'), ('unknown', 77, b'')]))
        for raw in (invalid, valid[:-1]):
            with self.assertRaises(automap.H.UnknownPrimitive if raw == invalid else ValueError):
                build_profile.parse(raw)
            self.assertEqual(dict(build_profile.members), {})
            self.assertEqual(dict(build_profile.order_samples), {})
        with tempfile.TemporaryDirectory() as td:
            native = Path(td) / 'sample.spp'
            with h5py.File(native, 'w') as f:
                f.create_dataset('bad', data=np.frombuffer(invalid, dtype='u1'))
                f.create_dataset('good', data=np.frombuffer(valid, dtype='u1'))
            versions = {}
            self.assertEqual(build_profile.process(native, versions), 1)
            self.assertEqual(set(versions), {'good'})
            self.assertEqual(set(build_profile.members), {'Type'})
            self.assertEqual(build_profile.members['Type']['value'][5], 1)
            self.assertIs(extract_v10_schema.parse, build_profile.parse)

    def test_undecoded_target_cannot_generate_destructive_rules(self):
        bad = InlineFixture().build(('Type', [('value', 77, b'')]))
        args = argparse.Namespace(print_diffs=False, non_interactive=True)
        def streams(path):
            return [('bad', bad, (automap.H.MAGIC, 0, 81))] if path == 'target' else []
        with mock.patch.object(automap.H, 'iter_hbo_streams', side_effect=streams), \
                mock.patch.object(automap, '_apply') as apply:
            with self.assertRaisesRegex(ValueError, 'undecoded target stream bad'):
                automap.map_pair('source', 'target', '12.1', '12', args, '')
        apply.assert_not_called()

    def test_verification_requires_an_actual_matching_stream(self):
        from lib.hbo_reserializer import HBOSerializer, runtime
        from lib.migration_profile import MigrationProfile
        saved = {name: value for name, value in vars(runtime).items() if name.isupper()}
        profile = MigrationProfile(dict(target_format='registry', target_max_data_version=17), str(ROOT))
        raw = RegistryFixture().build(('Type', [('value', 10, b'\x01')]))
        raw = raw[:8] + struct.pack('<I', 17) + raw[12:]
        for source_name, target_name, expected in (('source', 'target', False), ('shared', 'shared', True)):
            with tempfile.TemporaryDirectory() as td, mock.patch.multiple(runtime, **saved):
                runtime.bind(profile)
                source, target = Path(td) / 'hi.spp', Path(td) / 'lo.spp'
                for path, name in ((source, source_name), (target, target_name)):
                    with h5py.File(path, 'w') as f:
                        f.create_dataset(name, data=np.frombuffer(raw, dtype='u1'))
                output = io.StringIO()
                with mock.patch.object(automap, 'corpus_references', return_value=[('12', str(target)), ('12.1', str(source))]), \
                        mock.patch.object(automap, '_reload_with_profile', return_value=(argparse.Namespace(HBOSerializer=HBOSerializer), profile)), \
                        contextlib.redirect_stdout(output):
                    self.assertEqual(automap.cmd_verify(td, argparse.Namespace()), expected)
                self.assertIn(f'compared_streams={int(expected)}', output.getvalue())
        with mock.patch.object(automap, 'corpus_references', return_value=[('12', 'lo'), ('12.1', 'hi')]), \
                mock.patch.object(automap, '_reload_with_profile', return_value=(None, profile)), \
                mock.patch.object(automap.H, 'iter_hbo_streams', return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertFalse(automap.cmd_verify('', argparse.Namespace()))
        self.assertIn('compared_streams=0', output.getvalue())

    def test_unresolved_difference_is_reported_without_crashing_noninteractive_mapping(self):
        difference = dict(kind='TYPE', action='ambiguous', confidence='LOW', src_type='NewType')
        todos = []
        with mock.patch.object(automap.DS, 'resolve', return_value=None):
            automap._apply(difference, {}, {}, argparse.Namespace(non_interactive=True),
                           '2026-10-14', todos)
        self.assertEqual(len(todos), 1)
        self.assertIn('needs review', todos[0])

    def test_saved_revision_overrides_misleading_filename_and_corpus_accepts_any_name(self):
        with tempfile.TemporaryDirectory() as td:
            for filename, version in [('v8.1.spp', (12, 1, 5)), ('Butterfly.spp', (11, 1, 0))]:
                records = []
                for key, value in zip(('major', 'minor', 'patch'), version):
                    name = f'versionAtLastSave/{key}'.encode('utf-16-be')
                    records.append(struct.pack('>I', len(name)) + name + b'\x00\x00\x00\x02\x00'
                                   + struct.pack('>I', value))
                with h5py.File(Path(td) / filename, 'w') as f:
                    f.create_dataset('projectsettings.ini', data=np.frombuffer(
                        struct.pack('>I', len(records)) + b''.join(records), dtype='u1'))
            self.assertEqual(automap.parse_version(Path(td) / 'v8.1.spp'), '12.1.5')
            self.assertEqual([(label, Path(path).name) for label, path in automap.corpus_references(td)],
                             [('11.1', 'Butterfly.spp'), ('12.1', 'v8.1.spp')])

    def test_corpus_selects_newest_patch_numerically_without_a_patch_edge(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("v12.1.0.spp", "v12.1.4.spp", "v12.1.10.spp",
                         "v12.0.0.spp", "v9.0.0.spp", "v8.1.0.spp"):
                (Path(td) / name).touch()
            refs = automap.corpus_references(td)
            self.assertEqual(
                [(label, Path(path).name) for label, path in refs],
                [("8.1", "v8.1.0.spp"), ("9", "v9.0.0.spp"),
                 ("12", "v12.0.0.spp"), ("12.1", "v12.1.10.spp")],
            )
            self.assertTrue((Path(td) / "v12.1.0.spp").exists())

    def test_1214_replaces_1210_as_reference_for_existing_profile(self):
        with tempfile.TemporaryDirectory() as td:
            for name in ("v12.0.0.spp", "v12.1.0.spp", "v12.1.4.spp"):
                (Path(td) / name).touch()
            refs = automap.corpus_references(td)
            self.assertEqual([label for label, _ in refs], ["12", "12.1"])
            self.assertEqual(Path(refs[-1][1]).name, "v12.1.4.spp")

    def test_explicit_patch_pair_uses_runtime_format_labels(self):
        args = argparse.Namespace(vfrom=None, vto=None)
        summary = dict(applied=0, asked=0, todos=0, decode_fails=[])
        with mock.patch.object(automap, "map_pair", return_value=({}, {}, [], summary, {})) as mapper, \
             mock.patch.object(automap.H, "iter_hbo_streams", return_value=[]), \
             mock.patch.object(automap, "write_outputs", return_value=[]), \
             contextlib.redirect_stdout(io.StringIO()):
            automap.run_pair("v12.1.4.spp", "v12.0.0.spp", args, "2026-09-07")
        self.assertEqual(mapper.call_args.args[2:4], ("12.1", "12"))

    def test_same_format_pair_cannot_write_self_downgrade_profile(self):
        args = argparse.Namespace(vfrom="12.1.4", vto="12.1.0")
        with mock.patch.object(automap, "map_pair") as mapper:
            with self.assertRaisesRegex(ValueError, "Patch releases share a profile"):
                automap.run_pair("new.spp", "old.spp", args, "2026-09-07")
        mapper.assert_not_called()

    def test_empty_or_single_format_corpus_cannot_report_success(self):
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(automap.cmd_verify(td, argparse.Namespace()))
            (Path(td) / "v12.1.0.spp").touch()
            (Path(td) / "v12.1.4.spp").touch()
            self.assertFalse(automap.cmd_verify(td, argparse.Namespace()))


if __name__ == "__main__":
    unittest.main()
