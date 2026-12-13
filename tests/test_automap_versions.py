"""The developer tool that maps the differences between two Painter versions."""
import contextlib
import io
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock

import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "spp_downgrader"), str(ROOT / "spp_downgrader/debug")]
import automap  # noqa: E402
from engine import hbo, settings  # noqa: E402
from engine.profile import Profile, Step  # noqa: E402
from test_hbo import obj  # noqa: E402
from test_project_versions import settings_bytes  # noqa: E402


class AutomapTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def project(self, name, *roots, version=None, **streams):
        with h5py.File(self.base / name, "w") as file:
            for index, root in enumerate(roots):
                streams[f"stream{index}"] = hbo.write(root, True, 91)
            if version:
                streams[settings.DATASET] = settings_bytes(saved=version)
            for path, data in streams.items():
                file.create_dataset(path, data=np.frombuffer(data, "u1"))
        return self.base / name

    def compare(self, source, target, *known):
        return list(automap.compare(source, target, known))

    def test_the_saved_version_counts_more_than_the_file_name(self):
        self.project("v8.1.spp", version=(12, 1, 5))
        self.project("Butterfly.spp", version=(11, 1, 0))
        self.assertEqual(automap.saved_version(self.base / "v8.1.spp"), "12.1.5")
        self.assertEqual([(label, path.name) for label, path in automap.references(self.base)],
                         [("11.1", "Butterfly.spp"), ("12.1", "v8.1.spp")])

    def test_the_newest_patch_stands_for_its_version(self):
        for name in ("v12.1.0.spp", "v12.1.4.spp", "v12.1.10.spp", "v12.0.0.spp", "v9.0.0.spp", "v8.1.0.spp"):
            (self.base / name).touch()
        self.assertEqual([(label, path.name) for label, path in automap.references(self.base)],
                         [("8.1", "v8.1.0.spp"), ("9", "v9.0.0.spp"), ("12", "v12.0.0.spp"), ("12.1", "v12.1.10.spp")])
        with self.assertRaisesRegex(ValueError, "Patch releases share a profile"):
            automap.map_pair(self.base / "v12.1.4.spp", self.base / "v12.1.0.spp", self.base, ask=False)

    def test_changes_are_certain_only_when_the_values_prove_them(self):
        def both(source, target):
            return self.compare(obj("Type", value=source), obj("Type", value=target))
        self.assertEqual(both((5, 7), (9, 7)), [("field_retype", "Type.value", 9, True)])
        self.assertEqual(both((5, 1), (9, 7)), [("field_retype", "Type.value", 9, False)])
        self.assertEqual(both((9, 7), (21, 1 << 7)), [("field_value_transform", "Type.value", {"op": "channel_enum_to_legacy_bitmask", "code": 21}, True)])
        self.assertEqual(both([obj("A")], obj("A")), [("field_rekind", "Type.value", "object", True)])
        apart = self.compare(obj("Root", old=obj("Type", value=(5, 7))), obj("Root", new=obj("Type", value=(9, 7))))
        self.assertIn(("field_retype", "Type.value", 9, False), apart)

    def test_renames_need_the_same_fields_or_values(self):
        self.assertEqual(self.compare(obj("Old", a=True, b=1), obj("New", a=True, b=1)), [("type_rename", "Old", "New", True)])
        self.assertEqual(self.compare(obj("R", x=obj("Old", a=True)), obj("R", x=obj("Other", b=True))), [("blacklist", "Old", None, True)])
        self.assertEqual(self.compare(obj("R", old="name"), obj("R", new="name")), [("field_rename", "R.old", "new", False)])
        self.assertEqual(self.compare(obj("R", old=(9, 0)), obj("R", new=(9, 0)), "R"), [])

    def test_answers_are_asked_once_and_reused(self):
        proposal, decisions = ("field_rename", "Type.old", "first", False), {}
        for answer, entry in (("a", ["field_rename", "Type.old", "first"]), ("d", ["blacklist", "Type.old", None]),
                              ("other", ["field_rename", "Type.old", "other"]), ("s", None)):
            decisions = {}
            with mock.patch("builtins.input", return_value=answer) as asked:
                self.assertEqual(automap.decide(proposal, decisions, True), entry)
                self.assertEqual(automap.decide(proposal, json.loads(json.dumps(decisions)), True), entry)
            asked.assert_called_once()
        self.assertIsInstance(automap.decide(proposal, {}, False), str)
        self.assertIsInstance(automap.decide(("field_rename", "Type.old", "second", False), decisions, False), str)
        decisions = {}
        automap.decide(proposal, decisions, False)
        self.assertEqual(decisions, {})

    def test_a_mapping_writes_everything_seen_in_the_target(self):
        first, last = obj("Type", first=True, last=False), obj("Type", first=True, second=(5, 12345), last=False)
        source, target = self.project("12.1.spp", first, last), self.project("12.0.spp", first, last)
        self.assertEqual(automap.map_pair(source, target, self.base, ask=False), [])
        self.assertEqual(json.loads((self.base / "v12_schema.json").read_text()), {"Type": ["first", "second", "last"]})
        profile = json.loads((self.base / "v12.1_to_v12.json").read_text())
        self.assertEqual((profile["target_format"], profile["target_max_data_version"], profile["blacklist"]), ("registry", 91, []))
        self.assertNotIn("defaults", profile)

    def test_contradicting_field_orders_stop(self):
        self.assertEqual(automap.field_order([("a", "c"), ("a", "b", "c")]), ["a", "b", "c"])
        with self.assertRaisesRegex(ValueError, "contradicting orders"):
            automap.field_order([("a", "b"), ("b", "a")])

    def test_an_unreadable_target_writes_nothing(self):
        broken = hbo.write(obj("Type", value=(77, b"")), False, 81)
        source, target = self.project("12.1.spp", obj("Type")), self.project("12.0.spp", bad=broken)
        with self.assertRaisesRegex(ValueError, "bad of .* must be readable"):
            automap.map_pair(source, target, self.base / "out", ask=False)
        self.assertFalse((self.base / "out").exists())

    def test_verification_compares_real_streams(self):
        steps = Profile([Step(dict(target_format="registry", target_max_data_version=91, schema={"Type": ["kept"]}))])
        source = self.project("12.1.spp", obj("Type", kept=True, new=True))
        with mock.patch.object(automap, "load", return_value=steps):
            self.assertEqual(automap.verify(source, self.project("12.0.spp", obj("Type", kept=True))), (1, []))
            self.assertEqual(automap.verify(source, self.project("12.0.spp", obj("Type", other=True))),
                             (1, ["stream0: Type.kept is extra", "stream0: Type.other is missing"]))
            self.assertEqual(automap.verify(source, self.project("12.0.spp", elsewhere=hbo.write(obj("Type"), True, 91))), (0, []))

    def test_a_folder_with_one_version_is_no_success(self):
        for name in ("v12.1.0.spp", "v12.1.4.spp"):
            (self.base / name).touch()
        with mock.patch.object(sys, "argv", ["automap", "--corpus", str(self.base), "--verify"]), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stopped:
            automap.main()
        self.assertTrue(stopped.exception.code)


if __name__ == "__main__":
    unittest.main()
