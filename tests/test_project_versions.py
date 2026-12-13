"""Which version saved a project, and which steps lead from there to the version that is asked for."""
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "spp_downgrader"))
from engine import profile, settings  # noqa: E402
import uspp_tool  # noqa: E402


def settings_bytes(created=(11, 1, 0), saved=(12, 1, 5)):
    records = []
    for prefix, version in (("versionAtCreation", created), ("versionAtLastSave", saved)):
        for key, value in zip(("major", "minor", "patch"), version):
            name = f"{prefix}/{key}".encode("utf-16-be")
            records.append(struct.pack(">I", len(name)) + name + b"\0\0\0\2\0" + struct.pack(">I", value))
    return struct.pack(">I", len(records)) + b"".join(records)


class SettingsTests(unittest.TestCase):
    def test_the_last_save_decides(self):
        for versions, expected in (({}, (12, 1, 5)), ({"saved": (12, 0, 0)}, (12, 0, 0)), ({"saved": (12,)}, (12, 0)),
                                   ({"created": (12, 1, 300), "saved": ()}, (12, 1, 300))):
            with self.subTest(versions=versions):
                self.assertEqual(settings.read_version(settings_bytes(**versions)), dict(zip(settings.PARTS, expected)))
        self.assertIsNone(settings.read_version(b""))
        self.assertNotIn("patch", settings.read_version(settings_bytes()[:-1]))

    def test_a_conversion_changes_both_versions_and_nothing_else(self):
        source = settings_bytes(created=(11, 1, 300))
        self.assertEqual(settings.write_version(source, (8, 1, 0), inline=True), settings_bytes((8, 1, 0), (8, 1, 0)))

    def test_the_project_uuid_goes_where_painter_cannot_read_it(self):
        def texts(*names):
            return b"".join(struct.pack(">I", 2 * len(name)) + name.encode("utf-16-be") for name in names)
        source = struct.pack(">I", 8) + texts("projectUUID") + b"\0\0\0\x1e\0" + bytes(16) + settings_bytes()[4:] \
            + texts("projectUUID") + b"\0\0\0\x1e\0" + bytes(16)
        self.assertEqual(settings.write_version(source, (12, 1, 5), inline=False)[:4], source[:4])
        self.assertEqual(settings.write_version(source, (8, 1, 0), inline=True), settings_bytes((8, 1, 0), (8, 1, 0)))


class ProfileTests(unittest.TestCase):
    def folder(self, **files):
        """Use these profiles in place of the real ones."""
        folder = self.enterContext(tempfile.TemporaryDirectory())
        for name, rules in files.items():
            Path(folder, name.replace("_dot_", ".") + ".json").write_text(json.dumps(rules), "utf-8")
        self.enterContext(mock.patch.object(profile, "DATA", Path(folder)))

    def test_patch_releases_share_profiles(self):
        for target in ("12", "11.1", "10", "9", "8.1"):
            kind, steps, supported = uspp_tool.direction("12.1.5", target)
            self.assertEqual((kind, bool(steps), supported), ("downgrade", True, True))
        self.assertEqual(uspp_tool.direction("12.1.5", "12.1.0"), ("exact", None, True))
        self.assertEqual(uspp_tool.direction("11.1.0", "12.1.5"), ("native_upgrade", None, True))
        self.assertEqual(uspp_tool.direction("13.0.0", "12"), ("downgrade", None, False))
        self.assertEqual(profile.versions_below("12.1"), ["12.1", "12", "11", "10", "9", "8.1"])

    def test_versions_between_two_steps_use_the_lower_one(self):
        self.assertEqual(profile.snap_target("8.3"), "8.1")
        self.assertEqual([step.target for step in profile.load("11.1", "8.3").steps], ["10", "9", "8.1"])
        self.assertEqual([step.target for step in profile.load("8.3", "8.1").steps], ["8.1"])

    def test_overrides_add_to_a_profile_and_broken_files_stop(self):
        self.folder(v12_to_v11={"from": "12", "to": "11", "blacklist": ["One"], "type_rename": {"A": "B"}},
                    v12_to_v11_dot_overrides={"blacklist": ["Two"], "type_rename": {"C": "D"}})
        found = profile.load("12", "11")
        self.assertEqual((found.blacklist, found.renamed_types), ({"One", "Two"}, {"A", "C"}))
        (profile.DATA / "v12_to_v11.overrides.json").write_text("{invalid")
        with self.assertRaises(json.JSONDecodeError):
            profile.load("12", "11")
        self.folder(v12_to_v11={"schema_file": "missing.json"})
        with self.assertRaises(FileNotFoundError):
            profile.load("12", "11")

    def test_painter_12_2_uses_the_whole_12_1_schema(self):
        step, = profile.load("12.2", "12.1").steps
        # With a partial schema every other layer type looked unsupported, and 12.1 got images instead of layers.
        self.assertLessEqual(set(profile.load("12.1", "12").schema), set(step.schema))
        self.assertIn("symmetry", step.schema["DataActionFill"])
        self.assertEqual(step.data_version("paint/document.bin", 95), 91)

    def test_data_versions_go_down_but_never_up(self):
        for target in ("12", "11", "10", "9", "8.1"):
            steps = profile.load("12.1", target)
            self.assertEqual(steps.data_version("resources/123.spexp", 5), 4)
            self.assertEqual(steps.data_version("resources/456.spexp", 3), 3)

    def test_data_versions_follow_renamed_datasets(self):
        steps = profile.Profile([
            profile.Step(dict(target_max_data_version=40, dataset_renames={"old.bin": "middle.bin"}, data_version_map={"middle.bin": 30})),
            profile.Step(dict(target_max_data_version=50, dataset_renames={"middle.bin": "final.bin"}))])
        self.assertEqual(steps.dataset("old.bin"), "final.bin")
        self.assertEqual((steps.data_version("old.bin", 90), steps.data_version("other.bin", 90)), (30, 40))


if __name__ == "__main__":
    unittest.main()
