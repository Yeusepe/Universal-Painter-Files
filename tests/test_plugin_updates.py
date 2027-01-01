"""Qt update networking against owned HTTP servers and temporary plugin installs."""
import contextlib
import builtins
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
try:
    from PySide6 import QtCore, QtNetwork, QtWidgets
except ImportError:
    try:
        from PySide2 import QtCore, QtNetwork, QtWidgets
    except ImportError:
        QtCore = QtNetwork = QtWidgets = None

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(QtCore is None, "Install PySide6-Essentials or PySide2 for plugin Qt checks")
class PluginUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.app.setQuitOnLastWindowClosed(False)

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.window = QtWidgets.QMainWindow()
        self.window.show()
        parent = ModuleType("substance_painter")
        parent.__path__ = []
        modules = {"substance_painter": parent}
        for name in ("ui", "project", "logging", "event"):
            module = ModuleType("substance_painter." + name)
            setattr(parent, name, module)
            modules[module.__name__] = module
        parent.ui.get_main_window = lambda: self.window
        parent.ui.delete_ui_element = lambda obj: obj.deleteLater()
        parent.logging.info = mock.Mock()
        parent.event.DISPATCHER = mock.Mock()
        parent.event.GraphicalUserInterfaceStarted = object()
        painter = mock.patch.dict(sys.modules, modules)
        painter.start()
        self.addCleanup(painter.stop)
        self.spec = importlib.util.spec_from_file_location("qt_update_plugin", ROOT / "universal_spp_plugin/__init__.py")
        self.plugin = importlib.util.module_from_spec(self.spec)
        sys.modules[self.spec.name] = self.plugin
        self.spec.loader.exec_module(self.plugin)
        self.plugin.updater.PLUGIN_VERSION = "0.1.15"  # The servers below offer 0.1.16.
        self.plugin._menu = QtWidgets.QMenu("Universal", self.window)
        self.plugin.dialogs = mock.Mock()
        self.plugin.dialogs.prompt_update.return_value = ("later", False)
        self.plugin_root = self.base / "universal_spp_plugin"
        self.plugin_root.mkdir()
        (self.plugin_root / "__init__.py").write_bytes(b"# previous plugin\n")
        self.plugin.__file__ = str(self.plugin_root / "__init__.py")
        settings = mock.patch.dict(os.environ, USPP_SETTINGS_DIR=str(self.base / "settings"))
        settings.start()
        self.addCleanup(settings.stop)
        original = tempfile.TemporaryDirectory
        self.downloads = []
        def temporary_download(*args, **kwargs):
            kwargs["dir"] = str(self.base)
            work = original(*args, **kwargs)
            self.downloads.append(Path(work.name))
            return work
        self.plugin.tempfile = SimpleNamespace(TemporaryDirectory=temporary_download)
        self.mode, self.download_mode = "slow", "slow"
        self.requests = []

    def tearDown(self):
        self.plugin.close_plugin()
        self.window.close()
        self.window.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self.app.processEvents()
        self.assertFalse(self.app.findChildren(QtNetwork.QNetworkAccessManager))
        self.assertTrue(all(not p.exists() for p in self.downloads))
        self.assertFalse(any(isinstance(w, QtWidgets.QProgressDialog) for w in self.app.allWidgets()))

    def wait_for(self, predicate, seconds=3):
        deadline = time.monotonic() + seconds
        while not predicate():
            self.app.processEvents()
            if time.monotonic() >= deadline:
                self.fail("Qt operation did not finish")
            time.sleep(0.005)
        self.app.processEvents()

    @contextlib.contextmanager
    def server(self):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("universal_spp_plugin/__init__.py", b"# installed plugin\n")
            archive.writestr("universal_spp_plugin/data.bin", b"x" * 16384)
        packed = body.getvalue()
        owner, stopped = self, threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                owner.requests.append((self.path, {key.lower(): value for key, value in self.headers.items()}))
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/asset")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                release = self.path.startswith("/releases")
                mode = owner.mode if release else owner.download_mode
                if release:
                    data = json.dumps([{"tag_name": "v0.1.16", "assets": [{
                        "name": owner.plugin.updater.asset_name_for_version("0.1.16"), "browser_download_url": owner.url + "/redirect",
                        "digest": "sha256:" + hashlib.sha256(packed).hexdigest()}]}]).encode("utf-8")
                else:
                    data = packed
                if mode == "invalid": data = b"not JSON"
                if mode == "api-error": data = b'{"message":"rate limited"}'
                if mode == "mismatch": data = packed + b"changed"
                if mode == "slow": stopped.wait(0.2)
                if mode == "stall":
                    stopped.wait(2)
                    return
                try:
                    self.send_response(503 if mode == "http" else 200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    if mode == "disconnect":
                        self.wfile.write(data[:32])
                        return
                    step = 1 if mode == "trickle" else 1024
                    for i in range(0, len(data), step):
                        self.wfile.write(data[i:i + step])
                        self.wfile.flush()
                        if mode in ("slow", "trickle") and stopped.wait(0.015): break
                except ConnectionError:
                    pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%s" % server.server_port
        self.plugin.updater.RELEASES_API_URL = self.url + "/releases"
        thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
        thread.start()
        try:
            yield
        finally:
            stopped.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_slow_check_returns_immediately_keeps_events_and_uses_ui_thread(self):
        beats = []
        timer = QtCore.QTimer()
        timer.timeout.connect(lambda: beats.append(True))
        timer.start(10)
        def prompt(*args, **kwargs):
            self.assertEqual(QtCore.QThread.currentThread(), self.app.thread())
            return "later", False
        self.plugin.dialogs.prompt_update.side_effect = prompt
        try:
            with self.server():
                started = time.monotonic()
                self.plugin._check_for_updates(manual=True)
                self.assertLess(time.monotonic() - started, 0.15)
                self.plugin._check_for_updates(manual=True)
                self.wait_for(lambda: not self.plugin._update_check_running)
        finally:
            timer.stop()
        self.assertGreater(len(beats), 5)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][1]["x-github-api-version"], "2022-11-28")
        self.plugin.dialogs.prompt_update.assert_called_once_with("0.1.16", "0.1.15", automatic=False)

    def test_missing_optional_network_binding_leaves_plugin_and_converter_usable(self):
        original_import, original_module = builtins.__import__, importlib.import_module
        def imported(name, globals=None, locals=None, fromlist=(), level=0):
            if name.startswith("PySide") and "QtNetwork" in fromlist:
                raise ImportError("QtNetwork unavailable")
            return original_import(name, globals, locals, fromlist, level)
        def module(name, *args):
            if name.endswith(".QtNetwork"):
                raise ImportError("QtNetwork unavailable")
            return original_module(name, *args)
        with mock.patch.object(builtins, "__import__", side_effect=imported), \
             mock.patch.object(importlib, "import_module", side_effect=module):
            self.spec.loader.exec_module(self.plugin)
            self.plugin._menu = QtWidgets.QMenu("Universal", self.window)
            self.plugin.dialogs = mock.Mock()
            self.plugin._check_for_updates(manual=True)
            self.assertIn("QtNetwork unavailable", self.plugin.dialogs.error.call_args[0][0])
            result = self.plugin.progress.run_json_with_progress(None, "Converter", [
                sys.executable, "-I", "-B", "-c", "print('{}')"], timeout_ms=2000)
            self.assertEqual(result, (True, {}, ""))

    def test_auto_skip_interval_and_manual_preferences_survive_async_delivery(self):
        settings = self.plugin.updater.load_settings()
        settings["skipped_version"] = "0.1.16"
        self.plugin.updater.save_settings(settings)
        with self.server():
            self.plugin._check_for_updates()
            self.wait_for(lambda: not self.plugin._update_check_running)
            self.plugin.dialogs.prompt_update.assert_not_called()
            self.plugin._check_for_updates()
            self.assertIsNone(self.plugin._cancel_update_request)
            self.plugin.dialogs.prompt_update.return_value = ("skip", True)
            self.plugin._check_for_updates(manual=True)
            self.wait_for(lambda: not self.plugin._update_check_running)
        saved = self.plugin.updater.load_settings()
        self.assertFalse(saved["auto_check_enabled"])
        self.assertEqual(saved["skipped_version"], "0.1.16")
        self.assertEqual(len(self.requests), 2)

    def test_a_double_clicked_project_opens_once_the_window_is_up(self):
        """Painter 8.1 has no event for that, newer versions do."""
        for event in (True, False):
            with self.subTest(event=event):
                if not event:
                    del self.plugin.sp_event.GraphicalUserInterfaceStarted
                self.plugin.sp_ui.add_menu = self.plugin.sp_ui.add_action = mock.Mock()
                self.plugin.runner, self.plugin._prune_cache = mock.Mock(), mock.Mock()
                self.plugin._handled_launch, self.plugin._open_path = False, mock.Mock()
                self.plugin._launch_uspp_arg = lambda: "clicked.uspp"
                self.window.hide()
                self.plugin.start_plugin()
                self.app.processEvents()
                self.plugin._open_path.assert_not_called()
                self.window.show()
                if event:
                    self.plugin.sp_event.DISPATCHER.connect.call_args.args[1]()
                self.wait_for(lambda: self.plugin._open_path.called)
                self.plugin._open_path.assert_called_once_with("clicked.uspp")
                self.plugin.close_plugin()

    def test_http_json_and_api_errors_restore_check_state(self):
        for mode in ("http", "invalid", "api-error"):
            with self.subTest(mode=mode), self.server():
                self.mode = mode
                self.plugin._check_for_updates(manual=True)
                self.wait_for(lambda: not self.plugin._update_check_running)
        self.assertEqual(self.plugin.dialogs.error.call_count, 3)
        self.plugin.dialogs.prompt_update.assert_not_called()

    def test_automatic_request_failure_logs_without_opening_dialogs(self):
        with self.server():
            self.mode = "http"
            self.plugin._check_for_updates()
            self.wait_for(lambda: not self.plugin._update_check_running)
        self.plugin.dialogs.error.assert_not_called()
        self.plugin.dialogs.prompt_update.assert_not_called()
        self.assertTrue(any("update check skipped" in str(c) for c in self.plugin.sp_log.info.call_args_list))

    def test_preferences_changed_during_request_are_preserved(self):
        self.plugin.dialogs.prompt_update.return_value = ("skip", True)
        with self.server():
            self.plugin._check_for_updates(manual=True)
            settings = self.plugin.updater.load_settings()
            settings["raster_content_bit_depth"] = "8"
            self.plugin.updater.save_settings(settings)
            self.wait_for(lambda: not self.plugin._update_check_running)
        settings = self.plugin.updater.load_settings()
        self.assertEqual(settings["raster_content_bit_depth"], "8")
        self.assertFalse(settings["auto_check_enabled"])
        self.assertEqual(settings["skipped_version"], "0.1.16")

    def test_disabling_automatic_checks_during_request_suppresses_late_prompt(self):
        with self.server():
            self.plugin._check_for_updates()
            settings = self.plugin.updater.load_settings()
            settings["auto_check_enabled"] = False
            self.plugin.updater.save_settings(settings)
            self.wait_for(lambda: not self.plugin._update_check_running)
        self.plugin.dialogs.prompt_update.assert_not_called()

    def test_absolute_request_timer_aborts_stalled_and_trickling_peers(self):
        for mode in ("stall", "trickle"):
            received = []
            with self.subTest(mode=mode), self.server():
                self.mode = mode
                started = time.monotonic()
                self.plugin._update_get(self.url + "/releases", lambda data, error: received.append(error), timeout_ms=100)
                self.wait_for(lambda: bool(received))
                self.assertLess(time.monotonic() - started, 0.5)
                self.assertIn("timed out", received[0])

    def test_result_waits_until_conversion_finishes(self):
        with self.server():
            self.plugin._check_for_updates(manual=True)
            with self.plugin._busy_operation():
                self.wait_for(lambda: self.plugin._pending_update is not None)
                self.plugin.dialogs.prompt_update.assert_not_called()
            self.wait_for(lambda: not self.plugin._update_check_running)
        self.plugin.dialogs.prompt_update.assert_called_once()

    def test_close_discards_a_queued_result(self):
        with self.server():
            self.plugin._check_for_updates(manual=True)
            with self.plugin._busy_operation():
                self.wait_for(lambda: self.plugin._pending_update is not None)
                self.plugin.close_plugin()
            self.app.processEvents()
        self.plugin.dialogs.prompt_update.assert_not_called()
        self.assertIsNone(self.plugin._pending_update)

    def test_close_while_prompt_is_open_prevents_stale_install_action(self):
        def prompt(*args, **kwargs):
            self.plugin.close_plugin()
            return "install", False
        self.plugin.dialogs.prompt_update.side_effect = prompt
        with self.server():
            self.plugin._check_for_updates(manual=True)
            self.wait_for(lambda: not self.plugin._update_check_running)
        self.assertEqual(self.downloads, [])
        self.assertEqual((self.plugin_root / "__init__.py").read_bytes(), b"# previous plugin\n")

    def test_old_prompt_cannot_clear_a_reopened_plugins_active_request(self):
        calls = []
        def prompt(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                self.plugin.close_plugin()
                self.plugin._menu = QtWidgets.QMenu("Reopened", self.window)
                self.plugin._check_for_updates(manual=True)
            return "later", False
        self.plugin.dialogs.prompt_update.side_effect = prompt
        with self.server():
            self.plugin._check_for_updates(manual=True)
            self.wait_for(lambda: bool(calls))
            self.assertTrue(self.plugin._update_check_running)
            self.wait_for(lambda: not self.plugin._update_check_running)
        self.assertEqual(len(calls), 2)

    def test_close_and_hot_reload_abort_pending_requests_without_late_dialogs(self):
        for reload in (False, True):
            with self.subTest(reload=reload), self.server():
                self.plugin._menu = QtWidgets.QMenu("Universal", self.window)
                self.mode = "stall"
                self.plugin._check_for_updates(manual=True)
                self.wait_for(lambda: len(self.requests) >= int(reload) + 1)
                previous = self.plugin.dialogs
                if reload:
                    self.spec.loader.exec_module(self.plugin)
                    self.plugin.dialogs = mock.Mock()
                else:
                    self.plugin.close_plugin()
                self.app.processEvents()
                self.assertFalse(self.plugin._update_check_running)
                self.assertIsNone(self.plugin._cancel_update_request)
                previous.prompt_update.assert_not_called()

    def test_automatic_callback_queued_before_close_does_not_restart_a_request(self):
        with self.server(), mock.patch.object(self.plugin, "_update_get", wraps=self.plugin._update_get) as request:
            QtCore.QTimer.singleShot(0, self.plugin._auto_check_updates)
            self.plugin.close_plugin()
            self.app.processEvents()
            self.plugin._check_for_updates(manual=True)
            request.assert_not_called()
        self.assertIsNone(self.plugin._cancel_update_request)

    def test_redirected_download_streams_and_installs_verified_zip(self):
        self.plugin.dialogs.prompt_update.return_value = ("install", False)
        beats = []
        timer = QtCore.QTimer()
        timer.timeout.connect(lambda: beats.append(True))
        timer.start(10)
        try:
            with self.server():
                self.plugin._check_for_updates(manual=True)
                self.wait_for(lambda: self.plugin.dialogs.update_installed.called)
        finally:
            timer.stop()
        self.assertGreater(len(beats), 10)
        self.assertEqual((self.plugin_root / "__init__.py").read_bytes(), b"# installed plugin\n")
        self.assertEqual((self.plugin_root / "data.bin").stat().st_size, 16384)
        self.assertFalse(self.plugin._operation_active)
        self.assertEqual([p.split("?")[0] for p, _ in self.requests], ["/releases", "/redirect", "/asset"])

    def test_failed_downloads_and_wrong_digest_preserve_installed_plugin(self):
        self.plugin.dialogs.prompt_update.return_value = ("install", False)
        get = self.plugin._update_get
        def bounded(url, done, **options):
            if options.get("output") is not None:
                options["timeout_ms"] = 100
            return get(url, done, **options)
        self.plugin._update_get = bounded
        for mode in ("http", "disconnect", "mismatch", "trickle", "stall"):
            before = self.plugin.dialogs.error.call_count
            with self.subTest(mode=mode), self.server():
                self.download_mode = mode
                self.plugin._check_for_updates(manual=True)
                self.wait_for(lambda: self.plugin.dialogs.error.call_count > before)
            self.assertEqual((self.plugin_root / "__init__.py").read_bytes(), b"# previous plugin\n")
            self.assertFalse(self.plugin._operation_active)
            self.assertTrue(all(not p.exists() for p in self.downloads))

    def test_close_during_download_removes_partial_files_without_installation(self):
        for reload in (False, True):
            self.plugin._menu = QtWidgets.QMenu("Universal", self.window)
            self.plugin.dialogs.prompt_update.return_value = ("install", False)
            previous = self.plugin.dialogs
            before = len(self.requests)
            with self.subTest(reload=reload), self.server():
                self.plugin._check_for_updates(manual=True)
                self.wait_for(lambda: any(p == "/asset" for p, _ in self.requests[before:]))
                if reload:
                    self.spec.loader.exec_module(self.plugin)
                    self.plugin.dialogs = mock.Mock()
                else:
                    self.plugin.close_plugin()
                self.app.processEvents()
            self.assertEqual((self.plugin_root / "__init__.py").read_bytes(), b"# previous plugin\n")
            previous.update_installed.assert_not_called()
            self.assertFalse(self.plugin._operation_active)

    def test_download_write_failure_aborts_and_cleans_owned_files(self):
        self.plugin.dialogs.prompt_update.return_value = ("install", False)
        def cannot_write(*args, **kwargs):
            target = open(*args, **kwargs)
            wrapper = mock.MagicMock(wraps=target)
            wrapper.__enter__.return_value = wrapper
            wrapper.__exit__.side_effect = lambda *args: target.close()
            wrapper.write.side_effect = OSError("disk full")
            wrapper.close.side_effect = target.close
            return wrapper
        with mock.patch.object(self.plugin, "open", side_effect=cannot_write, create=True), self.server():
            self.plugin._check_for_updates(manual=True)
            self.wait_for(lambda: self.plugin.dialogs.error.called)
        self.assertIn("disk full", self.plugin.dialogs.error.call_args[0][0])
        self.assertEqual((self.plugin_root / "__init__.py").read_bytes(), b"# previous plugin\n")
        self.assertFalse(self.plugin._operation_active)

