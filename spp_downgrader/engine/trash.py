"""Moves files to the Recycle Bin or Trash, and fails where that is impossible, instead of deleting them."""
import os
from pathlib import Path


def recycle(path):
    path = str(Path(path).absolute())
    if os.name != "nt":
        from send2trash import send2trash
        send2trash(path)
        return
    # Windows would delete a file for good on a drive without a Recycle Bin, unless a sink stops it.
    import pythoncom
    from send2trash.win.IFileOperationProgressSink import FileOperationProgressSink
    from win32com.server.exception import COMException
    from win32com.shell import shell, shellcon

    class RecycleOnly(FileOperationProgressSink):
        def PreDeleteItem(self, flags, item):
            if not flags & shellcon.TSF_DELETE_RECYCLE_IF_POSSIBLE:
                raise COMException("This drive has no Recycle Bin", scode=-2147467260)  # E_ABORT

    pythoncom.CoInitialize()
    try:
        operation = pythoncom.CoCreateInstance(shell.CLSID_FileOperation, None, pythoncom.CLSCTX_ALL, shell.IID_IFileOperation)
        operation.SetOperationFlags(
            shellcon.FOF_NOCONFIRMATION | shellcon.FOF_NOERRORUI | shellcon.FOF_SILENT | shellcon.FOFX_EARLYFAILURE
            | 0x00080000 | 0x20000000)  # FOFX_RECYCLEONDELETE and FOFX_ADDUNDORECORD
        operation.DeleteItem(shell.SHCreateItemFromParsingName(path, None, shell.IID_IShellItem),
                             pythoncom.WrapObject(RecycleOnly(), shell.IID_IFileOperationProgressSink))
        if operation.PerformOperations() or operation.GetAnyOperationsAborted():
            raise OSError("Windows refused")
    except (pythoncom.com_error, OSError) as problem:
        raise OSError(f"{path} could not be moved to the Recycle Bin: {problem}") from problem
    finally:
        pythoncom.CoUninitialize()
