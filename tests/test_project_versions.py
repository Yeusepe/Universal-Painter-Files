import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import h5py
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'spp_downgrader'))
import uspp_tool
from spp_extractor import _parse_project_settings, _painter_version
from spp_builder import SPPBuilder
from lib import migration_profile


def settings_bytes(created=(11, 1, 0), saved=(12, 1, 5)):
    records = []
    for prefix, version in [('versionAtCreation', created), ('versionAtLastSave', saved)]:
        for key, value in zip(('major', 'minor', 'patch'), version):
            name = f'{prefix}/{key}'.encode('utf-16-be')
            records.append(struct.pack('>I', len(name)) + name + b'\x00\x00\x00\x02\x00'
                           + struct.pack('>I', value))
    return struct.pack('>I', len(records)) + b''.join(records)


class ProjectVersionTests(unittest.TestCase):
    def test_last_save_revision_wins_over_creation(self):
        self.assertEqual(_painter_version(_parse_project_settings(settings_bytes())),
                         dict(major=12, minor=1, patch=5))

    def test_version_records_survive_every_stream_chunk_boundary(self):
        raw = settings_bytes()
        expected = _parse_project_settings(raw)
        for split in range(1, len(raw)):
            with self.subTest(split=split):
                self.assertEqual(_parse_project_settings((raw[:split], raw[split:])), expected)
        self.assertEqual(_parse_project_settings(bytes([value]) for value in raw), expected)

    def test_profile_filename_uses_the_resolved_directory(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, SPP_PROFILE_DIR=directory):
            path = Path(directory) / 'custom.json'
            path.write_text(json.dumps({'from': '12', 'to': '11', 'blacklist': ['RetainedRule']}), encoding='utf-8')
            for name in ('custom', 'custom.json', str(path)):
                with self.subTest(name=name):
                    self.assertEqual(migration_profile.load(name).blacklist, ['RetainedRule'])

    def test_selected_profile_resources_and_overrides_cannot_be_silently_ignored(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(os.environ, SPP_PROFILE_DIR=directory):
            path = Path(directory) / 'custom.json'
            path.write_text(json.dumps({'defaults_file': 'required.json'}), encoding='utf-8')
            with self.assertRaises(FileNotFoundError):
                migration_profile.load('custom')
            (Path(directory) / 'required.json').write_text('{}', encoding='utf-8')
            (Path(directory) / 'custom.overrides.json').write_text('{invalid', encoding='utf-8')
            with self.assertRaises(json.JSONDecodeError):
                migration_profile.load('custom')

    def test_baseline_profile_is_not_rewritten_from_installed_sample_types(self):
        from sdk.hbo_fixtures import RegistryFixture
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            profiles, samples = base / 'profiles', base / 'resources/samples'
            profiles.mkdir()
            samples.mkdir(parents=True)
            (profiles / 'v12.1_to_v12.json').write_text(json.dumps(
                {'from': '12.1', 'to': '12', 'blacklist': ['BlacklistedType']}), encoding='utf-8')
            with h5py.File(samples / 'sample.spp', 'w') as native:
                native.create_dataset('paint/document.bin', data=np.frombuffer(
                    RegistryFixture().build(('BlacklistedType', [])), dtype='u1'))
            with mock.patch.dict(os.environ, SPP_TARGET_BINARY=str(base / 'Painter.exe')):
                self.assertEqual(migration_profile._major_baseline_profile('12', str(profiles)).blacklist,
                                 ['BlacklistedType'])

    def test_zero_and_missing_save_components_never_mix_with_creation(self):
        for saved, expected in [((12, 0, 0), dict(major=12, minor=0, patch=0)),
                                ((12,), dict(major=12, minor=0))]:
            with self.subTest(saved=saved):
                self.assertEqual(_painter_version(_parse_project_settings(
                    settings_bytes(created=(11, 1, 8), saved=saved))), expected)

    def test_painter_12_2_step_projects_onto_full_12_1_schema(self):
        step = migration_profile.load('v12.2_to_v12.1')
        v12 = migration_profile.load('v12.1_to_v12')
        # A partial schema made every unlisted layer-stack type look unsupported, so 12.1
        # targets were raster-baked into fills that lacked required members like symmetry.
        self.assertLessEqual(set(v12.schema), set(step.schema))
        self.assertIn('symmetry', step.schema['DataActionFill'])
        self.assertIn('symmetry', step.schema_defaults['DataActionFill'])
        self.assertEqual(step.data_version_map['paint/document.bin'], 91)

    def test_creation_fallback_and_full_width_patch(self):
        self.assertEqual(_painter_version(_parse_project_settings(
            settings_bytes(created=(12, 1, 300), saved=()))), dict(major=12, minor=1, patch=300))

    def test_truncated_integer_is_not_a_revision(self):
        parsed = _parse_project_settings(settings_bytes()[:-1])
        self.assertNotIn('.versionAtLastSave/patch', parsed)

    def test_downgrade_resets_both_patches_and_preserves_record_sizes(self):
        source = settings_bytes(created=(11, 1, 300))
        output = SPPBuilder()._patch_projectsettings_ini(source, 8, 1)
        self.assertEqual(len(source), len(output))
        parsed = _parse_project_settings(output)
        for prefix in ('.versionAtCreation/', '.versionAtLastSave/'):
            self.assertEqual([parsed[prefix + k] for k in ('major', 'minor', 'patch')], [8, 1, 0])

    def test_patch_releases_use_existing_profiles(self):
        with mock.patch.dict(os.environ, {'SPP_PROFILE_DIR': migration_profile._DEFAULT_PROFILE_DIR}):
            for target in ('12', '11.1', '10', '9', '8.1'):
                with self.subTest(target=target):
                    self.assertEqual(uspp_tool.resolve_direction('12.1.5', target), ('downgrade', True))
            self.assertEqual(uspp_tool.resolve_direction('12.1.5', '12.1.0'), ('exact', True))
            self.assertEqual(uspp_tool.resolve_direction('11.1.0', '12.1.5'), ('native_upgrade', True))
            self.assertEqual(uspp_tool.resolve_direction('13.0.0', '12'), ('downgrade', False))
            self.assertEqual(uspp_tool.compute_supported_versions('12.1.5'),
                             ['12.1', '12', '11', '10', '9', '8.1'])

    def test_older_manifest_can_report_metadata_patch(self):
        manifest = {'created_version': dict(major=12, minor=1)}
        self.assertEqual(uspp_tool.source_revision_of(manifest, {}), '12.1')
        self.assertEqual(uspp_tool.source_revision_of(manifest, {
            'painter_version': dict(major=12, minor=1, patch=5)}), '12.1.5')
        self.assertEqual(uspp_tool.source_revision_of(manifest, {
            'painter_version': dict(major=11, minor=1, patch=5)}), '12.1')

    def test_resource_version_cap_survives_composition_without_upgrading_old_presets(self):
        for target in ('12', '11', '10', '9', '8.1'):
            with self.subTest(target=target):
                profile = migration_profile.load(f'v12.1_to_v{target}')
                self.assertEqual(profile.data_version_for('resources/123.spexp', 5), 4)
                self.assertEqual(profile.data_version_for('resources/456.spexp', 3), 3)
                self.assertEqual(profile.data_version_for('paint/document.bin', 91),
                                 profile.data_version_map['paint/document.bin'])

    def test_ordered_version_caps_follow_intermediate_dataset_names(self):
        first = migration_profile.MigrationProfile(dict(target_max_data_version=40,
            dataset_renames={'old.bin': 'middle.bin'}, data_version_map={'middle.bin': 30}), str(ROOT))
        second = migration_profile.MigrationProfile(dict(target_max_data_version=50,
            dataset_renames={'middle.bin': 'final.bin'}), str(ROOT))
        profile = migration_profile._compose([first, second])
        self.assertEqual(profile.dataset_renames['old.bin'], 'final.bin')
        self.assertEqual(profile.data_version_for('old.bin', 90), 30)
        self.assertEqual(profile.data_version_for('other.bin', 90), 40)
        self.assertEqual(profile.data_version_for(None, 90), 40)

    def test_pack_plan_and_build_detect_content_and_stamp_actual_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            source = Path(td) / 'arbitrary project name.spp'
            archive = Path(td) / 'project.uspp'
            raw = settings_bytes()
            with h5py.File(source, 'w') as f:
                f.create_dataset('projectsettings.ini', data=np.frombuffer(raw, dtype='u1'))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(uspp_tool.cmd_pack(argparse.Namespace(
                    input=str(source), output=str(archive), verbose=False)), 0)
            manifest, meta = uspp_tool.load_manifest(archive)
            self.assertEqual(manifest['created_version'], dict(major=12, minor=1, patch=5))
            self.assertEqual(meta['painter_version'], manifest['created_version'])
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(uspp_tool.cmd_plan(argparse.Namespace(uspp=archive, target='11.1')), 0)
            plan = json.loads(stdout.getvalue())
            self.assertEqual(plan['source_revision'], '12.1.5')
            self.assertEqual(plan['direction'], 'downgrade')
            self.assertTrue(plan['supported'])

            for target, saved in [('12.1.0', (12, 1, 5)), ('13', (12, 1, 5)),
                                  ('12', (12, 0, 0)), ('11.1', (11, 0, 0)), ('8.3', (8, 1, 0))]:
                with self.subTest(target=target):
                    output = Path(td) / f'output-{target}.spp'
                    env = {k: v for k, v in os.environ.items() if not k.startswith('SPP_')}
                    env['PYTHONIOENCODING'] = 'utf-8'
                    result = subprocess.run([sys.executable, str(ROOT / 'spp_downgrader/uspp_tool.py'),
                        'build', '--uspp', str(archive), '--target', target, '-o', str(output)],
                        env=env, capture_output=True, text=True, encoding='utf-8')
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    with h5py.File(output, 'r') as f:
                        actual = bytes(f['projectsettings.ini'][()])
                    version = _painter_version(_parse_project_settings(actual))
                    self.assertEqual(version, dict(zip(('major', 'minor', 'patch'), saved)))
                    if target in ('12.1.0', '13'):
                        self.assertEqual(actual, raw)
            with h5py.File(source, 'r') as f:
                self.assertEqual(bytes(f['projectsettings.ini'][()]), raw)


if __name__ == '__main__':
    unittest.main()
