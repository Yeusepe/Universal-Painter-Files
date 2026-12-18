"""Universal SPP plugin for Substance Painter.

Adds a "Universal" menu with Open/Save that round-trips a version-independent .uspp:
opening converts it to the running Painter version (downgrading via the bundled
uspp_tool, or letting Painter upgrade natively), after a plain-English lossy warning.

Install: drop this folder into  Documents/Adobe/Adobe Substance 3D Painter/python/plugins/
Requires the bundled converter under bin/uspp_tool/ beside this file.
"""
import os
import json
import re
import shutil
import time
import tempfile
import traceback
import contextlib
from functools import partial
import importlib
import uuid
import zipfile

import substance_painter.ui as sp_ui
import substance_painter.project as sp_project
import substance_painter.logging as sp_log
import substance_painter.event as sp_event

try:
    from PySide6 import QtWidgets, QtCore, QtGui
    _PYSIDE = 6
    _QAction = QtGui.QAction          # QAction moved to QtGui in PySide6
except ImportError:
    from PySide2 import QtWidgets, QtCore
    _PYSIDE = 2
    _QAction = QtWidgets.QAction

_HOT_RELOAD = "_menu" in globals()
if _HOT_RELOAD and "_stop_update_requests" in globals():
    _stop_update_requests()

from .lib import runner, version, dialogs, progress, updater, legacy_uv_export

if _HOT_RELOAD:
    for _module in (runner, version, dialogs, progress, updater, legacy_uv_export):
        importlib.reload(_module)

_menu = None
_actions = []   # strong refs so Qt doesn't garbage-collect the menu actions
_file_action = None
_handled_launch = False   # open the launch-arg .uspp once per session, not on every reload
_operation_active = False
_update_check_running = False
_cancel_update_request = None
_pending_update = None
_CACHE = os.path.join(tempfile.gettempdir(), "USPPCache")
_TEMP_OPEN_MARK_CONTEXT = "UniversalSPP"
_FILENAME_SAFE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RASTER_CAPTURE_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                      "raster_capture_companion", "raster_capture.js")


def _parent():
    try:
        return sp_ui.get_main_window()
    except Exception:
        return None


def _log(msg):
    try:
        sp_log.info(f"[UniversalSPP] {msg}")
    except Exception:
        print(f"[UniversalSPP] {msg}")


@contextlib.contextmanager
def _busy_operation():
    global _operation_active
    previous = _operation_active
    _operation_active = True
    try:
        yield
    finally:
        _operation_active = previous
        if not previous and _pending_update is not None:
            QtCore.QTimer.singleShot(0, _deliver_update_result)


def _prune_cache(max_age_days=7):
    try:
        if not os.path.isdir(_CACHE):
            return
        cutoff = time.time() - max_age_days * 86400
        for name in os.listdir(_CACHE):
            p = os.path.join(_CACHE, name)
            if os.path.getmtime(p) < cutoff:
                try:
                    if os.path.isdir(p):
                        shutil.rmtree(p)
                    else:
                        os.remove(p)
                except OSError:
                    pass
    except Exception:
        pass


def _path_stem(path):
    text = str(path or "").replace("\\", "/")
    base = text.rsplit("/", 1)[-1]
    stem, _ext = os.path.splitext(base)
    return stem


def _safe_project_stem(path):
    stem = _path_stem(path).strip() or "Universal Project"
    stem = _FILENAME_SAFE_RE.sub(" ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    return (stem or "Universal Project")[:80]


def _read_uspp_source_file(uspp):
    try:
        with zipfile.ZipFile(uspp) as zf:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        return manifest.get("source_file") or None
    except Exception:
        return None


def _representative_source_path(src, uspp):
    if src.lower().endswith(".spp"):
        return src
    return _read_uspp_source_file(uspp) or src


def _temp_named_path(source_path, filename):
    os.makedirs(_CACHE, exist_ok=True)
    stem = _safe_project_stem(source_path)
    folder = os.path.join(_CACHE, f"open_{uuid.uuid4().hex}")
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, filename(stem))


def _temp_spp(source_path, target):
    def filename(stem):
        version = f" v{target}" if target else ""
        return f"{stem} - Universal{version}.spp"

    return _temp_named_path(source_path, filename)


def _temp_uspp(source_path):
    return _temp_named_path(source_path, lambda stem: f"{stem} - Universal Package.uspp")


def _mark_opened_copy_dirty(source_path, target):
    """Best-effort: make the converted temp project behave like an unsaved copy."""
    try:
        metadata_cls = getattr(sp_project, "Metadata", None)
        if metadata_cls is None:
            return False
        metadata = metadata_cls(_TEMP_OPEN_MARK_CONTEXT)
        stamp = f"{_safe_project_stem(source_path)}|v{target}|{uuid.uuid4().hex}"
        metadata.set("opened_copy", stamp)
        return True
    except Exception as e:
        _log(f"opened-copy save marker skipped: {e}")
        return False


def _mark_opened_copy_dirty_soon(source_path, target):
    if _mark_opened_copy_dirty(source_path, target):
        return

    def retry():
        _mark_opened_copy_dirty(source_path, target)

    try:
        execute_when_not_busy = getattr(sp_project, "execute_when_not_busy", None)
        if execute_when_not_busy:
            execute_when_not_busy(retry)
        else:
            QtCore.QTimer.singleShot(250, retry)
    except Exception as e:
        _log(f"opened-copy save marker retry skipped: {e}")


def _suggest_opened_spp_path(source, opened_from, target):
    folder = None
    for candidate in (opened_from, source):
        if candidate:
            candidate_dir = os.path.dirname(os.path.abspath(candidate))
            if os.path.isdir(candidate_dir):
                folder = candidate_dir
                break
    if folder is None:
        folder = os.path.expanduser("~/Documents")
    version = f" v{target}" if target else ""
    filename = f"{_safe_project_stem(source)} - Universal{version}.spp"
    return os.path.join(folder, filename)


def _same_path(a, b):
    if not a or not b:
        return False
    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


def _is_original_spp_path(path, source, opened_from):
    if not path.lower().endswith(".spp"):
        return False
    return any(
        candidate and candidate.lower().endswith(".spp") and _same_path(path, candidate)
        for candidate in (source, opened_from)
    )


def _choose_opened_spp_path(source, opened_from, target):
    suggested = _suggest_opened_spp_path(source, opened_from, target)
    while True:
        out = dialogs.save_spp(suggested)
        if not out:
            return None
        if not out.lower().endswith(".spp"):
            out += ".spp"
        if _is_original_spp_path(out, source, opened_from):
            dialogs.error("Choose a new file name for the opened copy.\nThe original project will not be overwritten.")
            suggested = _suggest_opened_spp_path(source, opened_from, target)
            continue
        return out


def _copy_to_open_destination(temp_spp, source, opened_from, target):
    out = _choose_opened_spp_path(source, opened_from, target)
    if not out:
        return None
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=".uspp-", suffix=".spp", dir=os.path.dirname(os.path.abspath(out)))
        os.close(fd)
        shutil.copy2(temp_spp, temporary)
        os.replace(temporary, out)
    except Exception as e:
        dialogs.error(f"Could not save the converted project.\n{e}")
        return None
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)
    return out


def _load_json_file(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _js_path(path):
    return os.path.abspath(path).replace("\\", "/")


def _raster_js_call(invocation):
    try:
        import substance_painter.js as sp_js
    except Exception as e:
        raise RuntimeError(f"Raster capture is not available in this Painter build: {e}")
    with open(_RASTER_CAPTURE_SCRIPT, "r", encoding="utf-8") as f:
        script = f.read()
    code = (
        "(function(){\n"
        + script
        + "\n"
        + invocation
        + "\n"
        + "return {ok:true};\n"
        + "})()"
    )
    return sp_js.evaluate(code)


def _wait_for_painter_evaluation(timeout_ms=30000):
    loop = QtCore.QEventLoop()
    state = {"done": False, "timed_out": False}

    def finish():
        state["done"] = True
        if loop.isRunning():
            loop.quit()

    def evaluated():
        QtCore.QTimer.singleShot(250, finish)

    def timed_out():
        state["timed_out"] = True
        finish()

    def arm():
        execute_when_not_busy = getattr(sp_project, "execute_when_not_busy", None)
        if execute_when_not_busy:
            execute_when_not_busy(evaluated)
        else:
            QtCore.QTimer.singleShot(1000, finish)

    timeout = QtCore.QTimer(loop)
    timeout.setSingleShot(True)
    timeout.timeout.connect(timed_out)
    timeout.start(timeout_ms)
    QtCore.QTimer.singleShot(0, arm)
    if not state["done"]:
        run = getattr(loop, "exec", None) or loop.exec_
        run()
    if state["timed_out"]:
        raise RuntimeError("Painter did not finish evaluating the temporary mask channel.")


def _capture_raster_js(plan_path, manifest_path, raster_settings):
    preparation_path = os.path.join(os.path.dirname(manifest_path), "preparation.json")
    options_path = os.path.join(os.path.dirname(manifest_path), "capture_options.json")
    with open(options_path, "w", encoding="utf-8") as f:
        json.dump({
            "content_bit_depth": raster_settings["raster_content_bit_depth"],
            "padding": raster_settings["raster_padding"],
        }, f)
    try:
        _raster_js_call(
            "prepareCapture({}, {});".format(
                json.dumps(_js_path(plan_path)), json.dumps(_js_path(preparation_path))
            )
        )
        _wait_for_painter_evaluation(
            timeout_ms=raster_settings["raster_evaluation_timeout_seconds"] * 1000
        )
        result = _raster_js_call(
            "capture({}, {}, {}, {});".format(
                json.dumps(_js_path(plan_path)),
                json.dumps(_js_path(manifest_path)),
                json.dumps(_js_path(preparation_path)),
                json.dumps(_js_path(options_path)),
            )
        )
    except Exception:
        try:
            _raster_js_call(
                "cleanupCapture({});".format(json.dumps(_js_path(preparation_path)))
            )
        except Exception as cleanup_error:
            raise RuntimeError(
                f"Temporary raster channel cleanup failed; recovery record retained at {preparation_path}: {cleanup_error}"
            ) from cleanup_error
        raise
    legacy_uv_export.expand_manifest_uv_tiles(manifest_path)
    return result


def _run_capture_with_dialog(plan_path, manifest_path, raster_settings):
    dlg = QtWidgets.QProgressDialog("Capturing raster fallback pixels...", None, 0, 0, _parent())
    dlg.setWindowTitle("Universal SPP")
    dlg.setWindowModality(QtCore.Qt.ApplicationModal)
    dlg.setCancelButton(None)
    dlg.setMinimumDuration(0)
    dlg.show()
    app = QtWidgets.QApplication.instance()
    if app:
        app.processEvents()
    try:
        return _capture_raster_js(plan_path, manifest_path, raster_settings)
    finally:
        dlg.close()
        dlg.deleteLater()


def _raster_capture_for_pack(spp, settings=None):
    """Return a capture directory for pack --raster-capture-dir, or None if no
    raster fallbacks are required. Raises if required fallbacks cannot be captured."""
    settings = updater._clean_settings(settings or updater.load_settings())
    if not settings["raster_capture_enabled"]:
        return None
    keep_failed = settings["keep_failed_raster_captures"]
    os.makedirs(_CACHE, exist_ok=True)
    capture_dir = tempfile.mkdtemp(prefix="raster_capture_", dir=_CACHE)
    plan_path = os.path.join(capture_dir, "plan.json")
    manifest_path = os.path.join(capture_dir, "manifest.json")
    argv, env = runner.raster_plan_args(spp, plan_path)
    ok, err = progress.run_with_progress(_parent(), "Planning raster fallbacks", argv, env)
    if not ok:
        shutil.rmtree(capture_dir, ignore_errors=True)
        raise RuntimeError(f"Could not plan raster fallbacks.\n{err}")
    plan = _load_json_file(plan_path)
    requests = list(plan.get("requests") or [])
    if not requests:
        shutil.rmtree(capture_dir, ignore_errors=True)
        return None
    try:
        _run_capture_with_dialog(plan_path, manifest_path, settings)
    except Exception:
        try:
            pending_cleanup = bool(_load_json_file(os.path.join(capture_dir, "preparation.json"))["added_materials"])
        except FileNotFoundError:
            pending_cleanup = False
        except Exception:
            pending_cleanup = True
        if pending_cleanup:
            _log(f"Temporary channel recovery record kept at {capture_dir}")
        elif not keep_failed:
            shutil.rmtree(capture_dir, ignore_errors=True)
        raise
    manifest = _load_json_file(manifest_path)
    have = {a.get("request_id") for a in manifest.get("assets") or [] if a.get("request_id")}
    have.update(r.get("request_id") for r in manifest.get("skipped_requests") or []
                if r.get("reason") == "unused_texture_set")
    missing = [r.get("id") for r in requests if r.get("id") not in have]
    warnings = list(manifest.get("warnings") or [])
    if missing or warnings:
        detail = []
        if missing:
            detail.append(f"{len(missing)} fallback request(s) had no captured pixels")
        if warnings:
            detail.extend(warnings[:5])
        if keep_failed:
            detail.append(f"Capture diagnostics were kept at {capture_dir}")
        else:
            shutil.rmtree(capture_dir, ignore_errors=True)
        raise RuntimeError("Could not capture every required raster fallback.\n" + "\n".join(detail))
    _log(f"captured {len(manifest.get('assets') or [])} raster fallback asset(s)")
    return capture_dir


# ------------------------------------------------------- double-click (launch argument)

def _launch_uspp_arg():
    """The .uspp path Painter was launched with, or None. Double-clicking a .uspp runs
    `Painter.exe "<path.uspp>"` (see runner.ensure_association); Painter exposes that to its
    embedded Qt app, so we read it from QApplication.arguments() -- the same source the QML
    `Qt.application.arguments` exposes."""
    try:
        app = QtWidgets.QApplication.instance()
        args = list(app.arguments()) if app else []
    except Exception:
        args = []
    for a in args[1:]:
        if a and a.lower().endswith(".uspp") and os.path.exists(a):
            return a
    return None


def _on_gui_started(_evt=None):
    """Painter's GUI is ready (modals/opening are safe now). If we were launched on a .uspp,
    open it -- exactly once per session."""
    global _handled_launch
    if _handled_launch:
        return
    _handled_launch = True
    uspp = _launch_uspp_arg()
    if uspp:
        _log(f"launch arg: opening {uspp}")
        _open_path(uspp)


def _open_launch_if_gui_up():
    """Plugin reloaded while Painter is already running: the GUI-started event already fired,
    so trigger off a visible main window instead (not visible during a fresh-launch load).
    Painter 8.1 never sends that event, so there we keep looking until the window is up."""
    if _menu is None:
        return
    try:
        mw = sp_ui.get_main_window()
        if mw is not None and mw.isVisible():
            _on_gui_started()
            return
    except Exception:
        pass
    if not hasattr(sp_event, "GraphicalUserInterfaceStarted"):
        QtCore.QTimer.singleShot(500, _open_launch_if_gui_up)


# ------------------------------------------------------------------- handlers

def on_open():
    if not runner.available():
        dialogs.error("Converter not found.\nExpected bin/uspp_tool/uspp_tool.exe beside the plugin.")
        return
    uspp = dialogs.open_uspp()
    if uspp:
        _open_path(uspp)


def _open_path(src):
    with _busy_operation():
        try:
            if not runner.available():
                dialogs.error("Converter not found.\nExpected bin/uspp_tool/uspp_tool.exe beside the plugin.")
                return
            if src.lower().endswith(".spp"):
                source_for_name = src
                uspp = _temp_uspp(source_for_name)
                argv, env = runner.pack_args(src, uspp)
                ok, err = progress.run_with_progress(_parent(), "Reading project", argv, env)
                if not ok:
                    dialogs.error(f"Could not read the project.\n{err}")
                    return
            else:
                uspp = src
                source_for_name = _representative_source_path(src, uspp)
            target = version.detect_running()
            if not target:
                dialogs.error("Could not detect the running Painter version.")
                return
            argv, env = runner.plan_args(uspp, target)
            ok, plan, err = progress.run_json_with_progress(
                _parent(), "Checking project compatibility", argv, env
            )
            if not ok:
                dialogs.error(f"Could not inspect the project.\n{err}")
                return

            if plan.get("migration_errors"):
                details = "\n".join(f"{item['dataset']}: {item['message']}" for item in plan["migration_errors"])
                dialogs.error(f"This migration has unresolved source-to-target values.\n{details}")
                return
            if not plan.get("supported"):
                dialogs.error(
                    f"This project was saved in v{plan.get('source_revision') or plan.get('source_version')} and cannot be "
                    f"converted to your version (v{plan.get('target_version')})."
                )
                return
            if plan.get("lossy"):
                if not dialogs.confirm_lossy(plan):
                    return
            elif plan.get("direction") == "native_upgrade":
                dialogs.info(
                    f"This project was saved in v{plan.get('source_revision') or plan['source_version']}. "
                    "Substance Painter will upgrade it to your version on open."
                )

            temp_out = _temp_spp(source_for_name, target)
            target_binary = version.running_binary()
            _log(f"open: target=v{target}  binary={target_binary}")
            argv, env = runner.build_args(uspp, target, temp_out, target_binary=target_binary)
            ok, err = progress.run_with_progress(_parent(), f"Converting project to v{target}", argv, env)
            if not ok:
                dialogs.error(f"Conversion failed.\n{err}")
                return
            out = _copy_to_open_destination(temp_out, source_for_name, src, target)
            if not out:
                return
            if sp_project.is_open():
                dirty = sp_project.needs_saving()
                if dirty and not dialogs.confirm(
                    "Close the current project and open the Universal file?\n"
                    "Unsaved changes in the current project will be lost."):
                    return
                sp_project.close()
            sp_project.open(out)
            _mark_opened_copy_dirty_soon(source_for_name, target)
            _log(f"opened {uspp} as v{target}")
        except Exception as e:
            _log("on_open error: " + traceback.format_exc())
            dialogs.error(f"Unexpected error opening Universal project:\n{e}")


def on_save():
    with _busy_operation():
        try:
            if not runner.available():
                dialogs.error("Converter not found.\nExpected bin/uspp_tool/uspp_tool.exe beside the plugin.")
                return
            if not sp_project.is_open():
                dialogs.error("Open a project first.")
                return
            # The graph and captured pixels must describe the same saved project.
            try:
                spp = sp_project.file_path()
            except Exception:
                spp = None
            if not spp or not os.path.exists(spp):
                dialogs.info("Save your project to a .spp first (File > Save), then export to Universal.")
                return
            try:
                if sp_project.needs_saving():
                    sp_project.save()
            except Exception as e:
                dialogs.error(f"Could not save the current project before export.\n{e}")
                return
            out = dialogs.save_uspp(os.path.splitext(spp)[0] + ".uspp")
            if not out:
                return
            capture_dir = None
            settings = updater.load_settings()
            try:
                capture_dir = _raster_capture_for_pack(spp, settings=settings)
                argv, env = runner.pack_args(
                    spp,
                    out,
                    raster_capture_dir=capture_dir,
                    raster_budget_mb=settings["raster_budget_mb"],
                )
                ok, err = progress.run_with_progress(_parent(), "Saving Universal Project", argv, env)
                if ok:
                    dialogs.info(f"Saved Universal project:\n{out}")
                else:
                    dialogs.error(f"Export failed.\n{err}")
            except Exception as e:
                _log("raster capture error: " + traceback.format_exc())
                dialogs.error(f"Export failed while capturing raster fallbacks.\n{e}")
            finally:
                if capture_dir:
                    shutil.rmtree(capture_dir, ignore_errors=True)
        except Exception as e:
            _log("on_save error: " + traceback.format_exc())
            dialogs.error(f"Unexpected error saving Universal project:\n{e}")


def _stop_update_requests():
    global _cancel_update_request, _pending_update, _update_check_running
    _pending_update = None
    cancel, _cancel_update_request = _cancel_update_request, None
    if cancel is not None:
        cancel()
    _update_check_running = False


def _deliver_update_result():
    global _pending_update
    if not _operation_active and _pending_update is not None:
        deliver, _pending_update = _pending_update, None
        deliver()


def _update_get(url, done, *, timeout_ms, output=None, progress=None, cleanup=None):
    global _cancel_update_request
    QtNetwork = importlib.import_module(f"PySide{_PYSIDE}.QtNetwork")
    manager = QtNetwork.QNetworkAccessManager(QtWidgets.QApplication.instance())
    manager.setRedirectPolicy(QtNetwork.QNetworkRequest.NoLessSafeRedirectPolicy)
    resources = contextlib.ExitStack()
    resources.callback(manager.deleteLater)
    if cleanup is not None:
        resources.callback(cleanup)
    try:
        target = resources.enter_context(open(output, "wb")) if output is not None else None
        request = QtNetwork.QNetworkRequest(QtCore.QUrl(url))
        request.setRawHeader(b"User-Agent", updater._USER_AGENT.encode("ascii"))
        if output is None:
            request.setRawHeader(b"Accept", b"application/vnd.github+json")
            request.setRawHeader(b"X-GitHub-Api-Version", b"2022-11-28")
        reply = manager.get(request)
        deadline = QtCore.QTimer(manager)
        deadline.setSingleShot(True)
        deadline.setTimerType(QtCore.Qt.PreciseTimer)
        error_message = ""

        def cancel():
            global _cancel_update_request
            if _cancel_update_request is cancel:
                _cancel_update_request = None
            deadline.stop()
            reply.blockSignals(True)
            reply.abort()
            with contextlib.suppress(OSError):
                resources.close()

        def read():
            nonlocal error_message
            try:
                target.write(bytes(reply.readAll()))
            except OSError as error:
                error_message = str(error)
                reply.abort()

        def expired():
            nonlocal error_message
            error_message = "Update request timed out."
            reply.abort()

        def finished():
            nonlocal error_message
            global _cancel_update_request
            deadline.stop()
            if _cancel_update_request is cancel:
                _cancel_update_request = None
            if target is not None:
                if not error_message and reply.error() == QtNetwork.QNetworkReply.NoError:
                    read()
                try:
                    target.close()
                except OSError as error:
                    error_message = str(error)
            error = error_message or (reply.errorString() if reply.error() != QtNetwork.QNetworkReply.NoError else "")
            data = bytes(reply.readAll()) if target is None and not error else None
            try:
                done(data, error)
            finally:
                resources.close()

        if target is not None:
            reply.readyRead.connect(read)
        if progress is not None:
            reply.downloadProgress.connect(lambda received, total: progress(
                "Downloading update...", received / total if total > 0 else None))
        reply.finished.connect(finished)
        deadline.timeout.connect(expired)
        _cancel_update_request = cancel
        deadline.start(timeout_ms)
    except BaseException:
        resources.close()
        raise


def _update_progress_dialog():
    dlg = QtWidgets.QProgressDialog("Downloading update...", None, 0, 0, _parent())
    dlg.setWindowTitle("Universal SPP")
    dlg.setWindowModality(QtCore.Qt.ApplicationModal)
    dlg.setCancelButton(None)
    dlg.setMinimumDuration(0)
    dlg.show()

    def update(message, fraction):
        dlg.setLabelText(message)
        if fraction is None:
            dlg.setRange(0, 0)
        else:
            dlg.setRange(0, 100)
            dlg.setValue(max(0, min(100, int(fraction * 100))))

    return dlg, update


def _install_update(info):
    resources = contextlib.ExitStack()
    menu = _menu
    try:
        work = resources.enter_context(tempfile.TemporaryDirectory(prefix="uspp_update_download_"))
        resources.enter_context(_busy_operation())
        dlg, update_progress = _update_progress_dialog()
        resources.callback(dlg.deleteLater)
        resources.callback(dlg.close)
        path = os.path.join(work, info.asset_name)

        def downloaded(_data, error):
            try:
                if error:
                    raise updater.UpdateError(error)
                update_progress("Verifying update...", None)
                updater.validate_update_zip(path, info.sha256)
                update_progress("Installing update...", None)
                updater.install_zip(path, plugin_root=os.path.dirname(os.path.abspath(__file__)))
                if _menu is menu:
                    dialogs.update_installed(info.version)
            except Exception as error:
                _log("update install error: " + traceback.format_exc())
                dialogs.error(f"Update failed.\n{error}", "Universal SPP Updates")

        _update_get(info.download_url, downloaded, timeout_ms=120_000, output=path,
                    progress=update_progress, cleanup=resources.close)
    except BaseException:
        resources.close()
        raise


def _show_update_result(manual, menu, data, error):
    global _update_check_running
    try:
        if _menu is not menu:
            return
        settings = updater.load_settings()
        if not manual and not settings["auto_check_enabled"]:
            return
        try:
            if error:
                raise updater.UpdateError(error)
            info = updater.latest_update_from_releases(json.loads(data.decode("utf-8")), updater.PLUGIN_VERSION,
                include_prereleases=settings.get("include_prereleases", False))
        except Exception as problem:
            if manual:
                dialogs.error(f"Could not check for updates.\n{problem}", "Universal SPP Updates")
            else:
                _log(f"update check skipped: {problem}")
            return
        if info is None:
            if manual:
                dialogs.up_to_date(updater.PLUGIN_VERSION)
            return
        if not manual and settings.get("skipped_version") == info.version:
            _log(f"update v{info.version} skipped by user preference")
            return
        action, disable_auto = dialogs.prompt_update(info.version, updater.PLUGIN_VERSION, automatic=not manual)
        if _menu is not menu:
            return
        if disable_auto:
            settings["auto_check_enabled"] = False
            updater.save_settings(settings)
        if action == "skip":
            settings["skipped_version"] = info.version
            updater.save_settings(settings)
        elif action == "install":
            try:
                _install_update(info)
            except Exception as problem:
                _log("update install error: " + traceback.format_exc())
                dialogs.error(f"Update failed.\n{problem}", "Universal SPP Updates")
    finally:
        if _menu is menu:
            _update_check_running = False


def _receive_update_result(manual, menu, data, error):
    global _pending_update
    _pending_update = partial(_show_update_result, manual, menu, data, error)
    _deliver_update_result()


def _check_for_updates(manual=False):
    global _update_check_running
    if _menu is None or _update_check_running:
        return
    if _operation_active:
        if manual:
            dialogs.info("Try again after the current Universal SPP operation finishes.", "Universal SPP Updates")
        else:
            QtCore.QTimer.singleShot(60000, _auto_check_updates)
        return

    settings = updater.load_settings()
    if not manual and not updater.should_auto_check(settings):
        return
    settings = updater.mark_checked(settings)
    _update_check_running = True
    menu = _menu

    received = partial(_receive_update_result, manual, menu)

    try:
        _update_get(f"{updater.RELEASES_API_URL}?per_page=30", received, timeout_ms=10_000)
    except Exception as error:
        received(None, str(error))


def on_check_updates():
    _check_for_updates(manual=True)


def on_plugin_settings():
    settings = updater.load_settings()
    action, settings = dialogs.plugin_settings(
        settings,
        updater.format_last_checked(settings),
        updater.RELEASES_PAGE_URL,
    )
    updater.save_settings(settings)
    if action == "check_now":
        _check_for_updates(manual=True)


def _auto_check_updates():
    if _menu is None:
        return
    try:
        mw = _parent()
        if mw is not None and hasattr(mw, "isVisible") and not mw.isVisible():
            QtCore.QTimer.singleShot(10000, _auto_check_updates)
            return
    except Exception:
        pass
    _check_for_updates(manual=False)


# --------------------------------------------------------------- lifecycle

def start_plugin():
    global _menu, _actions
    _prune_cache()
    # Parent the menu to the main window — Painter's menu bar can't render the popup
    # of an orphan QMenu (shows the title but the dropdown is empty/dead).
    mw = getattr(sp_ui, "get_main_window", lambda: None)()
    _menu = QtWidgets.QMenu("Universal", mw) if mw is not None else QtWidgets.QMenu("Universal")
    # addAction(text) returns an action the menu OWNS; keep strong refs too.
    a_open = _menu.addAction("Open Universal...")
    a_open.triggered.connect(on_open)
    a_save = _menu.addAction("Save as Universal...")
    a_save.triggered.connect(on_save)
    _menu.addSeparator()
    a_check_updates = _menu.addAction("Check for Updates...")
    a_check_updates.triggered.connect(on_check_updates)
    a_plugin_settings = _menu.addAction("Plugin Settings...")
    a_plugin_settings.triggered.connect(on_plugin_settings)
    _actions = [a_open, a_save, a_check_updates, a_plugin_settings]
    sp_ui.add_menu(_menu)
    global _file_action
    try:
        _file_action = _QAction("Save as Universal (.uspp)…", mw)
        _file_action.triggered.connect(on_save)
        sp_ui.add_action(sp_ui.ApplicationMenu.File, _file_action)
    except Exception as e:
        _log(f"File-menu action setup failed: {e}")
    try:
        if runner.ensure_association(version.running_binary()):
            _log("registered .uspp double-click association")
    except Exception as e:
        _log(f"association setup skipped: {e}")
    try:
        if hasattr(sp_event, "GraphicalUserInterfaceStarted"):
            sp_event.DISPATCHER.connect(sp_event.GraphicalUserInterfaceStarted, _on_gui_started)
        QtCore.QTimer.singleShot(0, _open_launch_if_gui_up)
    except Exception as e:
        _log(f"launch-arg handler setup failed: {e}")
    try:
        QtCore.QTimer.singleShot(8000, _auto_check_updates)
    except Exception as e:
        _log(f"automatic update check setup failed: {e}")
    _log(f"plugin started: '{_menu.title()}' with {len(_menu.actions())} actions, "
         f"main_window={'yes' if mw is not None else 'NO'}, PySide={_PYSIDE}")


def close_plugin():
    global _menu, _actions, _file_action
    _stop_update_requests()
    try:
        sp_event.DISPATCHER.disconnect(sp_event.GraphicalUserInterfaceStarted, _on_gui_started)
    except Exception:
        pass
    if _file_action is not None:
        try:
            sp_ui.delete_ui_element(_file_action)
        except Exception:
            pass
        _file_action = None
    if _menu is not None:
        try:
            sp_ui.delete_ui_element(_menu)
        except Exception:
            pass
        _menu = None
    _actions = []
    _log("plugin closed")


if __name__ == "__main__":
    start_plugin()
