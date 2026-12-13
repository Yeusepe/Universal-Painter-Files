"""Execute plugin project handlers with injected host APIs, without launching Painter."""
import ast
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import tempfile
import traceback
from types import SimpleNamespace
import unittest
from unittest import mock


PLUGIN = Path(__file__).resolve().parents[1] / "universal_spp_plugin/__init__.py"


class PluginProjectTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse(PLUGIN.read_text(encoding="utf-8"), filename=str(PLUGIN))
        names = {"_open_path", "on_save", "_copy_to_open_destination", "_capture_raster_js", "_raster_capture_for_pack"}
        functions = ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names],
                               type_ignores=[])
        self.project, self.dialogs = mock.Mock(), mock.Mock()
        runner, progress, version = mock.Mock(), mock.Mock(), mock.Mock()
        runner.available.return_value = True
        runner.plan_args.return_value = ([], {})
        runner.build_args.return_value = ([], {})
        progress.run_json_with_progress.return_value = (True, {"supported": True}, "")
        progress.run_with_progress.return_value = (True, "")
        version.detect_running.return_value = "12"
        self.ns = dict(os=os, json=json, shutil=shutil, tempfile=tempfile, traceback=traceback,
                       sp_project=self.project, dialogs=self.dialogs, runner=runner,
                       progress=progress, version=version, _busy_operation=contextlib.nullcontext,
                       _parent=lambda: None, _log=mock.Mock(),
                       _representative_source_path=lambda *args: "original.spp",
                       _temp_spp=lambda *args: "converted.spp", _mark_opened_copy_dirty_soon=mock.Mock(),
                       _raster_capture_for_pack=mock.Mock(), updater=mock.Mock())
        self.ns.update(_raster_js_call=mock.Mock(), _js_path=lambda path: str(path),
                       _wait_for_painter_evaluation=mock.Mock(),
                       legacy_uv_export=mock.Mock(spec=["expand_manifest_uv_tiles"]))
        exec(compile(functions, str(PLUGIN), "exec"), self.ns)
        self.capture_for_pack = self.ns["_raster_capture_for_pack"]
        self.ns["_raster_capture_for_pack"] = mock.Mock()
        self.copy_handler = self.ns["_copy_to_open_destination"]
        self.ns["_copy_to_open_destination"] = mock.Mock(return_value="output.spp")

    def test_capture_uses_host_export_without_needing_executable_discovery(self):
        with tempfile.TemporaryDirectory() as directory:
            self.ns["version"].running_binary.return_value = None
            self.ns["_raster_js_call"].side_effect = [None, "captured"]
            result = self.ns["_capture_raster_js"]("plan.json", str(Path(directory) / "manifest.json"),
                dict(raster_content_bit_depth="source", raster_padding="transparent", raster_evaluation_timeout_seconds=10))
            self.assertEqual(result, "captured")
            self.ns["_wait_for_painter_evaluation"].assert_called_once_with(timeout_ms=10000)
            self.ns["legacy_uv_export"].expand_manifest_uv_tiles.assert_called_once()

    def test_preparation_and_export_errors_both_call_channel_cleanup(self):
        for stage in ("prepare", "export"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                bridge = self.ns["_raster_js_call"]
                bridge.reset_mock()
                bridge.side_effect = ([RuntimeError("prepare failed"), None] if stage == "prepare"
                                      else [None, RuntimeError("export failed"), None])
                with self.assertRaisesRegex(RuntimeError, stage + " failed"):
                    self.ns["_capture_raster_js"]("plan.json", str(Path(directory) / "manifest.json"),
                        dict(raster_content_bit_depth="source", raster_padding="transparent", raster_evaluation_timeout_seconds=10))
                self.assertTrue(bridge.call_args.args[0].startswith("cleanupCapture("))

    def test_failed_cleanup_keeps_the_recovery_record_even_when_diagnostics_are_disabled(self):
        for cleanup_fails in (False, True):
            with self.subTest(cleanup_fails=cleanup_fails), tempfile.TemporaryDirectory() as directory:
                base = Path(directory)
                self.ns["_CACHE"] = directory
                settings = dict(raster_capture_enabled=True, keep_failed_raster_captures=False,
                    raster_content_bit_depth="source", raster_padding="transparent", raster_evaluation_timeout_seconds=10)
                self.ns["updater"]._clean_settings.return_value = settings
                self.ns["_load_json_file"] = lambda path: json.loads(Path(path).read_text(encoding="utf-8"))
                def plan(spp, path):
                    Path(path).write_text(json.dumps(dict(requests=[dict(id="needed")])), encoding="utf-8")
                    return [], {}
                self.ns["runner"].raster_plan_args.side_effect = plan
                self.ns["_run_capture_with_dialog"] = self.ns["_capture_raster_js"]
                def bridge(script):
                    folder = next(base.glob("raster_capture_*"))
                    record = folder / "preparation.json"
                    if script.startswith("prepareCapture("):
                        record.write_text(json.dumps(dict(added_materials=["A"])), encoding="utf-8")
                        raise RuntimeError("prepare failed")
                    if cleanup_fails:
                        raise RuntimeError("host cleanup failed")
                    record.write_text(json.dumps(dict(added_materials=[])), encoding="utf-8")
                self.ns["_raster_js_call"].side_effect = bridge
                with self.assertRaises(RuntimeError) as caught:
                    self.capture_for_pack("source.spp", settings=settings)
                folders = list(base.glob("raster_capture_*"))
                if cleanup_fails:
                    self.assertEqual(len(folders), 1)
                    self.assertIn(str(folders[0] / "preparation.json"), str(caught.exception))
                    self.assertEqual(self.ns["_load_json_file"](folders[0] / "preparation.json")["added_materials"], ["A"])
                else:
                    self.assertEqual(folders, [])

    def test_unresolved_migration_does_not_build_or_touch_the_current_project(self):
        self.ns['progress'].run_json_with_progress.return_value = (True, dict(supported=True,
            migration_errors=[dict(dataset='paint/document.bin', message='No mapping for Owner.settings')]), '')
        self.ns['_open_path']('input.uspp')
        self.ns['runner'].build_args.assert_not_called()
        self.dialogs.confirm_lossy.assert_not_called()
        self.project.close.assert_not_called()
        self.project.open.assert_not_called()
        self.assertIn('Owner.settings', self.dialogs.error.call_args.args[0])

    def test_unknown_dirty_state_does_not_close_project(self):
        self.project.is_open.return_value = True
        self.project.needs_saving.side_effect = RuntimeError("state unavailable")
        self.ns["_open_path"]("input.uspp")
        self.project.close.assert_not_called()
        self.project.open.assert_not_called()
        self.dialogs.error.assert_called_once()

    def test_unrelated_open_failure_does_not_close_or_retry(self):
        self.project.is_open.return_value = False
        self.project.open.side_effect = RuntimeError("unreadable converted file")
        self.ns["_open_path"]("input.uspp")
        self.project.open.assert_called_once_with("output.spp")
        self.project.close.assert_not_called()

    def test_cancelled_unsaved_changes_leave_project_open(self):
        self.project.is_open.return_value = True
        self.project.needs_saving.return_value = True
        self.dialogs.confirm.return_value = False
        self.ns["_open_path"]("input.uspp")
        self.project.close.assert_not_called()
        self.project.open.assert_not_called()

    def test_failed_required_save_or_dirty_query_does_not_export_stale_disk_data(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "saved.spp"
            source.write_bytes(b"old disk state")
            self.project.file_path.return_value = str(source)
            for failure in ("save", "needs_saving"):
                with self.subTest(failure=failure):
                    self.project.save.side_effect = None
                    self.project.needs_saving.side_effect = None
                    self.project.needs_saving.return_value = True
                    getattr(self.project, failure).side_effect = OSError("save state unavailable")
                    self.ns["on_save"]()
                    self.ns["_raster_capture_for_pack"].assert_not_called()
                    self.ns["runner"].pack_args.assert_not_called()
                    self.dialogs.save_uspp.assert_not_called()
                    self.assertEqual(source.read_bytes(), b"old disk state")

    def test_failed_copy_preserves_the_previous_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "existing.spp"
            output.write_bytes(b"previous project")
            self.ns["_choose_opened_spp_path"] = lambda *args: str(output)

            def fail_copy(source, destination):
                Path(destination).write_bytes(b"partial write")
                raise OSError("copy failed")

            with mock.patch.object(shutil, "copy2", side_effect=fail_copy):
                self.assertIsNone(self.copy_handler("temporary.spp", "original.spp", "input.uspp", "12"))
            self.assertEqual(output.read_bytes(), b"previous project")
            self.assertEqual(list(Path(directory).glob(".uspp-*")), [])


class PluginVersionTests(unittest.TestCase):
    def setUp(self):
        path = PLUGIN.parent / "lib/version.py"
        spec = importlib.util.spec_from_file_location("plugin_version_under_test", path)
        self.version = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.version)

    def test_default_install_uses_javascript_when_the_python_version_api_is_absent_or_fails(self):
        for app in (SimpleNamespace(), SimpleNamespace(version=mock.Mock(side_effect=RuntimeError("unavailable")))):
            with self.subTest(app=app):
                evaluate = mock.Mock(return_value="12.2.0")
                def import_api(name):
                    if name == "substance_painter.application":
                        return app
                    if name == "substance_painter.js":
                        return SimpleNamespace(evaluate=evaluate)
                    raise ImportError(name)
                with mock.patch("importlib.import_module", side_effect=import_api), \
                        mock.patch.object(self.version.sys, "executable", r"C:\Program Files\Adobe\Adobe Substance 3D Painter\Adobe Substance 3D Painter.exe"):
                    self.assertEqual(self.version.detect_running(), "12.2")
                evaluate.assert_called_once_with("alg.version.painter")

    def test_a_versioned_folder_does_not_substitute_for_an_unavailable_application_api(self):
        with mock.patch("importlib.import_module", side_effect=ImportError("API unavailable")), \
                mock.patch.object(self.version.sys, "executable", r"C:\Program Files\Adobe\Adobe Substance 3D Painter v12.1\Adobe Substance 3D Painter.exe"):
            self.assertIsNone(self.version.detect_running())


if __name__ == "__main__":
    unittest.main()
