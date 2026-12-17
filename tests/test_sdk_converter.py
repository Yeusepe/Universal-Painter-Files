"""The SDK driving the real converter on synthetic projects; Painter is not involved."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import h5py
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
import uspp
from uspp import Archive, Converter, USPPError
from uspp.session import Session
from sdk.hbo_fixtures import RegistryFixture
from sdk.project_fixtures import language_spp
from test_project_versions import settings_bytes

TOOL = ROOT / "spp_downgrader/uspp_tool.py"


class ConverterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()  # On macOS the temporary folder is a link.
        self.source = language_spp(self.base, points=20, builder=RegistryFixture)
        with h5py.File(self.source, "a") as native:
            native.create_dataset("projectsettings.ini", data=np.frombuffer(settings_bytes(), dtype="u1"))
        self.converter = Converter(TOOL)

    def assert_error(self, code, action):
        with self.assertRaises(USPPError) as caught:
            action()
        self.assertEqual(caught.exception.code, code, caught.exception)
        return str(caught.exception)

    def pack(self):
        output = self.base / "packed.uspp"
        self.assertIsNone(self.converter.convert(self.source, output))
        self.assert_error("OUTPUT_EXISTS", lambda: self.converter.convert(self.source, output))
        with self.assertRaises(ValueError):
            self.converter.convert(output, self.base / "no-target.spp")
        return output

    def test_a_session_never_converts_away_unsaved_edits(self):
        session, packed = Session(self.converter), str(self.pack())
        self.addCleanup(session.close)
        layer = session.list(packed, "layers")["items"][0]["$node"]
        self.assertEqual(session.plan(packed, "12")["blockers"], [])
        session.edit(packed, layer, "label", "Unsaved")
        for action in (lambda: session.plan(packed, "12"), lambda: session.convert(packed, str(self.base / "no.spp"), "12", True)):
            self.assert_error("CONVERSION_BLOCKED", action)
        session.close(packed)
        session.convert(packed, str(self.base / "yes.spp"), "12", True)
        self.assertEqual(session.list(str(self.base / "yes.spp"), "layers")["items"][0]["name"], "Ink")

    def test_spp_opens_edits_and_rebuilds_exactly(self):
        before = hashlib.sha256(self.source.read_bytes()).digest()
        with uspp.open(self.source, converter=self.converter) as project:
            version = project.version
            self.assertEqual(project.layers[0].name, "Ink")
            self.assertEqual(project.archive.read_dataset("opaque"), b"\0uninterpreted\xff")
            plain = project.save(self.base / "plain.uspp")
            project.layers[0].name = "Edited"
            edited = project.save(self.base / "edited.uspp")
        self.assertFalse(self.converter.plan(plain, version).lossy)
        output = self.base / "rebuilt.spp"
        self.assertEqual(self.converter.convert(plain, output, version).direction, "exact")
        with h5py.File(self.source) as old, h5py.File(output) as new:
            self.assertEqual(set(old), set(new))
            for name in ("opaque", "numbers", "paint/document.bin"):
                self.assertEqual((old[name][()].tobytes(), old[name].dtype, old[name].shape),
                                 (new[name][()].tobytes(), new[name].dtype, new[name].shape))
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).digest(), before)
        # Edits must never disappear silently, through the SDK or the converter itself.
        self.assertIn("SDK edits", self.assert_error("CONVERSION_BLOCKED", lambda: self.converter.convert(edited, self.base / "no.spp", version)))
        for command in (["plan"], ["build", "-o", str(self.base / "no.spp")]):
            result = subprocess.run([sys.executable, str(TOOL), command[0], "--uspp", str(edited), "--target", version, *command[1:]],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("SDK edits", result.stdout + result.stderr)
        self.assertFalse((self.base / "no.spp").exists())

    def test_downgrade_needs_approval_and_reports_unrecognised_types(self):
        packed = self.pack()
        target = "12"
        plan = self.converter.plan(packed, target)
        self.assertEqual(plan.direction, "downgrade")
        self.assertTrue(any("FutureApplicationFeature is an unrecognised object type" in loss for loss in plan.losses), plan.losses)
        self.assert_error("CONVERSION_LOSSY", lambda: self.converter.convert(packed, self.base / "low.spp", target))
        self.assertFalse((self.base / "low.spp").exists())
        self.converter.convert(packed, self.base / "low.spp", target, allow_lossy=True)
        with uspp.open(self.base / "low.spp", converter=self.converter) as project:
            self.assertEqual(project.layers[0].name, "Ink")
            self.assertEqual(project.archive.read_dataset("opaque"), b"\0uninterpreted\xff")

    def test_a_conversion_the_engine_cannot_do_is_blocked_by_the_plan(self):
        with h5py.File(self.source, "a") as native, h5py.File(language_spp(self.base, name="inline.spp", points=1)) as inline:
            del native["paint/document.bin"]
            native.create_dataset("paint/document.bin", data=inline["paint/document.bin"][()])
        packed = self.pack()
        self.assertIn("framing", self.converter.plan(packed, "12").blockers[0])
        self.assert_error("CONVERSION_BLOCKED", lambda: self.converter.convert(packed, self.base / "no.spp", "12", allow_lossy=True))

    def test_datasets_stored_in_other_files_are_refused(self):
        (self.base / "private.bin").write_bytes(b"private")
        with h5py.File(self.source, "a") as native:
            native.create_dataset("external", shape=(7,), dtype="u1", external=[(str(self.base / "private.bin"), 0, 7)])
        self.assertIn("another file", self.assert_error("CONVERTER_FAILED", lambda: self.pack()))

    def test_changed_untouched_data_is_caught_before_publication(self):
        packed = self.pack()
        with Archive(packed) as archive:
            member = archive.member("opaque")
            tampered = archive.write(self.base / "tampered.uspp", {member: b"\0UNINTERPRETED\xff"})
            version = f"{archive.manifest['created_version']['major']}.{archive.manifest['created_version']['minor']}"
        real = Converter._run

        def swap(converter, command, *arguments, **options):
            if command == "build":
                arguments = tuple(tampered if a == packed else a for a in arguments)
            return real(converter, command, *arguments, **options)
        with mock.patch.object(Converter, "_run", swap):
            self.assert_error("CONVERTER_FAILED", lambda: self.converter.convert(packed, self.base / "bad.spp", version))
        self.assertFalse((self.base / "bad.spp").exists())
        self.assertEqual(list(self.base.glob(".uspp-*")), [])

    def test_missing_slow_and_cancelled_tools_fail_clearly(self):
        with self.assertRaises(FileNotFoundError):
            Converter(self.base / "absent.exe").plan(self.source, "12")
        slow = self.base / "slow.py"
        slow.write_text("import time; time.sleep(60)")
        self.assert_error("LIMIT", lambda: Converter(slow, timeout=0.3).plan(self.source, "12"))
        cancel = threading.Event()
        cancel.set()
        self.assert_error("CANCELLED", lambda: Converter(slow).plan(self.source, "12", cancel=cancel))


if __name__ == "__main__":
    unittest.main()
