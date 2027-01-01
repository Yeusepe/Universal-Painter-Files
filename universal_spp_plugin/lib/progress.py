"""Qt-owned converter processes with progress, cancellation and deadlines."""
import codecs
import json

from . import runner


def _qt():
    try:
        from PySide6 import QtCore, QtGui, QtWidgets
    except ImportError:
        from PySide2 import QtCore, QtGui, QtWidgets
    return QtCore, QtGui, QtWidgets


def _run_with_progress(parent, title, argv, env_extra=None, *, timeout_ms=120_000):
    """Show a modal progress dialog while `argv` runs as a QProcess. Parses the tool's
    __USPP_PROGRESS__ lines (and phase prefixes) to drive the bar/status.

    Returns ``(ok, error, stdout)``. Standard output and error are kept separate so
    callers can safely parse JSON without an incidental warning corrupting it.
    The operation defaults to two minutes; cancellation/expiry kills the owned
    converter, with at most five seconds of synchronous termination cleanup.
    """
    if type(timeout_ms) is not int or timeout_ms <= 0:
        raise ValueError("timeout_ms must be a positive integer")
    QtCore, _, QtWidgets = _qt()
    out = {"ok": False, "err": ""}

    dlg = QtWidgets.QProgressDialog(title, "Cancel", 0, 0, parent)
    dlg.setWindowTitle("Universal SPP")
    dlg.setWindowModality(QtCore.Qt.ApplicationModal)
    dlg.setMinimumDuration(0)
    dlg.setAutoClose(False)
    dlg.setAutoReset(False)
    dlg.setMinimumWidth(440)

    proc = QtCore.QProcess(dlg)
    proc.setProcessChannelMode(QtCore.QProcess.SeparateChannels)
    env = QtCore.QProcessEnvironment.systemEnvironment()
    env.insert("USPP_PROGRESS", "1")
    for k, v in (env_extra or {}).items():
        env.insert(k, v)
    proc.setProcessEnvironment(env)
    # Don't flash a console window for the child console exe (Windows).
    if hasattr(proc, "setCreateProcessArgumentsModifier"):
        proc.setCreateProcessArgumentsModifier(
            lambda a: setattr(a, "flags", a.flags | 0x08000000))   # CREATE_NO_WINDOW

    stdout_log = []
    stderr_log = []
    stdout_buf = {"s": ""}
    stderr_buf = {"s": ""}
    stdout_decoder = codecs.getincrementaldecoder("utf-8")("replace")
    stderr_decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def handle(line):
        if line.startswith(runner._PROGRESS_TAG):
            parts = line.split("\t")
            if len(parts) >= 3:
                try:
                    f = float(parts[1])
                    dlg.setRange(0, 0 if f < 0 else 1000)
                    if f >= 0:
                        dlg.setValue(round(max(0, min(1, f)) * 1000))
                    if parts[2]:
                        dlg.setLabelText(title + "\n" + parts[2])
                except Exception:
                    pass
            return
        if line:
            stdout_log.append(line)
            for prefix, friendly in runner._PHASES:
                if prefix in line:
                    dlg.setLabelText(title + "\n" + friendly)
                    break

    def on_read_stdout():
        stdout_buf["s"] += stdout_decoder.decode(bytes(proc.readAllStandardOutput()))
        while "\n" in stdout_buf["s"]:
            line, stdout_buf["s"] = stdout_buf["s"].split("\n", 1)
            handle(line.rstrip("\r"))

    def on_read_stderr():
        stderr_buf["s"] += stderr_decoder.decode(bytes(proc.readAllStandardError()))
        while "\n" in stderr_buf["s"]:
            line, stderr_buf["s"] = stderr_buf["s"].split("\n", 1)
            line = line.rstrip("\r")
            if line:
                stderr_log.append(line)

    def on_finished(code, _status=None):
        on_read_stdout()
        on_read_stderr()
        stdout_buf["s"] += stdout_decoder.decode(b"", final=True)
        stderr_buf["s"] += stderr_decoder.decode(b"", final=True)
        if stdout_buf["s"]:
            handle(stdout_buf["s"].rstrip("\r"))
            stdout_buf["s"] = ""
        if stderr_buf["s"]:
            stderr_log.append(stderr_buf["s"].rstrip("\r"))
            stderr_buf["s"] = ""
        out["ok"] = not out["err"] and code == 0 and proc.exitStatus() == QtCore.QProcess.NormalExit
        diagnostic = stderr_log + stdout_log
        out["err"] = out["err"] or ("" if out["ok"] else ("\n".join(diagnostic[-10:]) or f"exited {code}"))
        deadline.stop()
        dlg.accept()

    def stop(message):
        out["err"] = out["err"] or message
        proc.kill()
        dlg.reject()

    def on_error(error):
        if error == QtCore.QProcess.FailedToStart:
            stop(proc.errorString() or "Converter process could not start")

    proc.readyReadStandardOutput.connect(on_read_stdout)
    proc.readyReadStandardError.connect(on_read_stderr)
    proc.finished.connect(on_finished)  # Painter 11's Qt refuses to pick an overload by its types.
    proc.errorOccurred.connect(on_error)
    dlg.canceled.connect(lambda: stop("Converter cancelled."))
    deadline = QtCore.QTimer(dlg)
    deadline.setTimerType(QtCore.Qt.PreciseTimer)
    deadline.setSingleShot(True)
    deadline.timeout.connect(lambda: stop(f"Converter exceeded {timeout_ms / 1000:g} seconds."))

    try:
        deadline.start(timeout_ms)
        proc.start(argv[0], list(argv[1:]))
        if proc.state() != QtCore.QProcess.NotRunning:
            (dlg.exec if hasattr(dlg, "exec") else dlg.exec_)()
        if proc.state() != QtCore.QProcess.NotRunning and not out["err"]:
            out["err"] = "Converter cancelled."
    finally:
        deadline.stop()
        if proc.state() != QtCore.QProcess.NotRunning:
            proc.kill()
            proc.waitForFinished(5000)
        if proc.state() != QtCore.QProcess.NotRunning:
            # Keep an unresponsive native process object alive without blocking Painter.
            proc.readyReadStandardOutput.disconnect(on_read_stdout)
            proc.readyReadStandardError.disconnect(on_read_stderr)
            proc.finished.disconnect(on_finished)
            proc.errorOccurred.disconnect(on_error)
            proc.setParent(QtWidgets.QApplication.instance())
            proc.finished.connect(proc.deleteLater)
            out["err"] += "\nConverter did not stop within five seconds."
        else:
            proc.deleteLater()
        dlg.deleteLater()
    return out["ok"], out["err"], "\n".join(stdout_log)


def run_with_progress(parent, title, argv, env_extra=None, *, timeout_ms=120_000):
    """Run a converter command while keeping Painter's event loop responsive."""
    ok, err, _stdout = _run_with_progress(parent, title, argv, env_extra, timeout_ms=timeout_ms)
    return ok, err


def run_json_with_progress(parent, title, argv, env_extra=None, *, timeout_ms=120_000):
    """Run a converter command responsively and decode its JSON standard output.

    Returns ``(ok, value, error)`` so malformed output follows the same visible
    error path as process startup and non-zero exits.
    """
    ok, err, stdout = _run_with_progress(parent, title, argv, env_extra, timeout_ms=timeout_ms)
    if not ok:
        try:
            return False, None, json.loads(stdout)["error"]
        except (KeyError, TypeError, ValueError):
            return False, None, err
    try:
        return True, json.loads(stdout), ""
    except (TypeError, ValueError) as exc:
        return False, None, f"Converter returned invalid JSON: {exc}"
