"""Real Qt dialogs/processes with owned Python children; no Painter session."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6 import QtCore, QtWidgets
except ImportError:
    try:
        from PySide2 import QtCore, QtWidgets
    except ImportError:
        QtCore = QtWidgets = None

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("progress_plugin_lib", ROOT / "universal_spp_plugin/lib/__init__.py")
package = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = package
SPEC.loader.exec_module(package)
progress = importlib.import_module("progress_plugin_lib.progress")
dialogs = importlib.import_module("progress_plugin_lib.dialogs")


@unittest.skipIf(QtCore is None, "Install PySide6-Essentials or PySide2 for plugin Qt checks")
class PluginProgressTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.finished, self.states, self.processes = [], [], []
        original = QtCore.QProcess
        finished, states, processes = self.finished, self.states, self.processes
        class RecordedProcess(original):
            def __init__(self, parent):
                super().__init__(parent)
                processes.append(self)
                self.finished.connect(lambda code, status: finished.append((code, status)))
                self.stateChanged.connect(lambda state: states.append(state))
        patch = mock.patch.object(QtCore, "QProcess", RecordedProcess)
        patch.start()
        self.addCleanup(patch.stop)

    def tearDown(self):
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.app.processEvents()
        self.assertFalse(any(isinstance(w, QtWidgets.QProgressDialog) for w in self.app.allWidgets()))

    def command(self, code, *arguments):
        path = self.base / "converter helper.py"
        path.write_text(code, encoding="utf-8")
        return [sys.executable, "-I", "-B", str(path)] + list(arguments)

    def assert_stopped(self):
        self.assertTrue(self.finished)
        self.assertEqual(self.states[-1], QtCore.QProcess.NotRunning)

    def test_a_long_list_of_losses_does_not_push_the_buttons_off_the_screen(self):
        fields = [f"paint/document.bin: DataChannel.field{i} is absent from the target schema." for i in range(70)]
        plan = dict(source_version="12.1", target_version="8.1", lost_features=["Symmetry will be reset.", *fields])
        shown = []
        with mock.patch.object(dialogs, "_exec", side_effect=lambda box: shown.append((box.text(), box.detailedText()))
                               or QtWidgets.QMessageBox.Ok):
            self.assertTrue(dialogs.confirm_lossy(plan))
        (text, details), = shown
        self.assertIn("Symmetry will be reset.", text)
        self.assertIn("70 smaller changes", text)
        self.assertNotIn("field0", text)
        self.assertEqual(details.splitlines(), fields)

    def test_progress_json_environment_and_event_processing_survive_normal_completion(self):
        pulses = []
        beat = QtCore.QTimer()
        beat.timeout.connect(lambda: pulses.append(True))
        beat.start(10)
        try:
            result = progress.run_json_with_progress(None, "Conversion", self.command(
                "import os,sys,time,json\n"
                "print('__USPP_PROGRESS__\\t-1\\tBusy',flush=True)\n"
                "print('__USPP_PROGRESS__\\t1\\tWriting',flush=True)\n"
                "print('warning stays on stderr',file=sys.stderr,flush=True)\n"
                "time.sleep(0.2)\n"
                "print(json.dumps(dict(args=sys.argv[1:],flag=os.environ['USPP_PROGRESS'],extra=os.environ['USPP_QT_TEST'])))\n",
                "literal ; $() ` argument"), {"USPP_QT_TEST": "present"}, timeout_ms=2000)
        finally:
            beat.stop()
        self.assertEqual(result, (True, {"args": ["literal ; $() ` argument"], "flag": "1", "extra": "present"}, ""))
        self.assertGreater(len(pulses), 2)
        self.assert_stopped()

    def test_deadline_kills_hung_converter_and_preserves_existing_files(self):
        source, output = self.base / "source.spp", self.base / "output.uspp"
        source.write_bytes(b"source")
        output.write_bytes(b"previous output")
        started = time.monotonic()
        ok, error = progress.run_with_progress(None, "Conversion", self.command(
            "import time,sys\nfrom pathlib import Path\ntime.sleep(30)\nPath(sys.argv[1]).write_bytes(b'late overwrite')\n",
            str(output)), timeout_ms=200)
        self.assertFalse(ok)
        self.assertIn("exceeded", error)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(source.read_bytes(), b"source")
        self.assertEqual(output.read_bytes(), b"previous output")
        self.assert_stopped()

    def test_cancel_button_kills_converter(self):
        def cancel():
            dialog = self.app.activeModalWidget()
            dialog.findChild(QtWidgets.QPushButton).click()
        QtCore.QTimer.singleShot(100, cancel)
        started = time.monotonic()
        ok, error = progress.run_with_progress(None, "Conversion", self.command("import time\ntime.sleep(30)\n"), timeout_ms=2000)
        self.assertFalse(ok)
        self.assertIn("cancelled", error)
        self.assertLess(time.monotonic() - started, 1)
        self.assert_stopped()

    def test_early_dialog_exit_cancels_instead_of_starting_another_wait_loop(self):
        QtCore.QTimer.singleShot(100, lambda: self.app.activeModalWidget().accept())
        started = time.monotonic()
        ok, error = progress.run_with_progress(None, "Conversion", self.command("import time\ntime.sleep(30)\n"), timeout_ms=2000)
        self.assertFalse(ok)
        self.assertIn("cancelled", error)
        self.assertLess(time.monotonic() - started, 1)
        self.assert_stopped()

    def test_startup_failure_returns_without_a_dialog_wait(self):
        started = time.monotonic()
        ok, error = progress.run_with_progress(None, "Missing tool", [str(self.base / "missing.exe")], timeout_ms=2000)
        self.assertFalse(ok)
        self.assertTrue(error)
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual(self.states[-1], QtCore.QProcess.NotRunning)

    def test_process_that_outlives_cleanup_retains_safe_qt_ownership(self):
        QtCore.QTimer.singleShot(100, lambda: self.app.activeModalWidget().accept())
        with mock.patch.object(QtCore.QProcess, "kill"), \
             mock.patch.object(QtCore.QProcess, "waitForFinished", return_value=False) as wait:
            ok, error = progress.run_with_progress(None, "Late process", self.command("import time\ntime.sleep(.4)\n"), timeout_ms=2000)
        self.assertFalse(ok)
        self.assertIn("did not stop", error)
        wait.assert_called_once_with(5000)
        retained = self.processes[-1]
        self.assertIs(retained.parent(), self.app)
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        loop = QtCore.QEventLoop()
        retained.finished.connect(loop.quit)
        QtCore.QTimer.singleShot(1500, loop.quit)
        with mock.patch("sys.excepthook") as unhandled:
            (loop.exec if hasattr(loop, "exec") else loop.exec_)()
            unhandled.assert_not_called()
        self.assert_stopped()

    def test_nonzero_exit_keeps_stderr_and_partial_last_line(self):
        ok, error = progress.run_with_progress(None, "Failure", self.command(
            "import sys\nsys.stdout.write('last stdout')\nsys.stderr.write('fatal detail')\nsys.exit(4)\n"), timeout_ms=2000)
        self.assertFalse(ok)
        self.assertIn("fatal detail", error)
        self.assertIn("last stdout", error)
        self.assert_stopped()

    def test_invalid_json_uses_existing_failure_result(self):
        ok, value, error = progress.run_json_with_progress(None, "Invalid reply", self.command("print('not JSON')\n"), timeout_ms=2000)
        self.assertFalse(ok)
        self.assertIsNone(value)
        self.assertIn("invalid JSON", error)
        self.assert_stopped()

    def test_an_error_in_json_is_shown_without_the_json(self):
        command = self.command("import sys\nprint('{\"error\": \"update the plugin\"}')\nsys.exit(2)\n")
        self.assertEqual(progress.run_json_with_progress(None, "Too new", command, timeout_ms=2000), (False, None, "update the plugin"))
        self.assert_stopped()

    def test_utf8_split_between_notifications_is_preserved_in_json_and_diagnostics(self):
        for exit_code in (0, 4):
            with self.subTest(exit_code=exit_code):
                command = self.command("import sys,time\n"
                    "sys.stdout.buffer.write(b'{\"name\":\"\\xe2');sys.stdout.flush()\n"
                    "sys.stderr.buffer.write(b'detail \\xe2');sys.stderr.flush()\n"
                    "time.sleep(.1)\n"
                    "sys.stdout.buffer.write(b'\\x98\\x83\"}');sys.stdout.flush()\n"
                    "sys.stderr.buffer.write(b'\\x98\\x83');sys.stderr.flush()\n"
                    "sys.exit(%s)\n" % exit_code)
                ok, value, error = progress.run_json_with_progress(None, "Unicode", command, timeout_ms=2000)
                self.assertEqual(ok, exit_code == 0)
                if ok:
                    self.assertEqual(value, {"name": "\u2603"})
                else:
                    self.assertIn("detail \u2603", error)
                self.assert_stopped()
