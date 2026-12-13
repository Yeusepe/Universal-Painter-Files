"""uspp COMMAND ... runs one command; uspp serve answers JSON-RPC 2.0, one message per line."""
import argparse
import inspect
import json
import os
import queue
import sys
import threading
from . import Converter, USPPError, __version__
from .session import Session


def describe(error):
    return error.to_dict() if isinstance(error, USPPError) else dict(code=type(error).__name__, message=str(error))


def answer(session, message):
    """Run one JSON-RPC request and return its response."""
    try:
        method, params = message["method"], message.get("params", {})
        command = getattr(session, method) if method in session.COMMANDS else None
        if command is None:
            raise LookupError(f"Unknown method {method!r}")
        inspect.signature(command).bind(**params)
    except Exception as error:
        outcome = dict(error=dict(code=-32601 if isinstance(error, LookupError) else -32602, message=str(error)))
    else:
        try:
            outcome = dict(result=command(**params))
        except Exception as error:  # One bad request must not end the session.
            outcome = dict(error=dict(code=-32000, message=str(error), data=describe(error)))
    return dict(jsonrpc="2.0", id=message.get("id"), **outcome)


def serve(session, source, target):
    """Answer requests in order. {"method": "cancel", "params": {"id": N}} stops one that is waiting or running."""
    waiting, cancelled, running = queue.Queue(), set(), [None]

    def receive():
        for line in source:
            try:
                message = json.loads(line)
            except ValueError:
                message = None
            message = message if isinstance(message, dict) else {}  # Answered as an error, in turn.
            if message.get("method") == "cancel":
                cancelled.add(str((message.get("params") or {}).get("id")))
                if str(running[0]) in cancelled:
                    session.cancel.set()
            else:
                waiting.put(message)
        waiting.put(None)

    threading.Thread(target=receive, daemon=True).start()
    while (message := waiting.get()) is not None:
        running[0] = message.get("id")
        session.cancel.clear()
        if str(running[0]) in cancelled:
            session.cancel.set()
        target.write(json.dumps(answer(session, message)).encode() + b"\n")
        target.flush()


def _value(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="uspp", description="Read, edit and convert Substance 3D Painter projects")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--tool", default=os.environ.get("USPP_TOOL"), help="uspp_tool.exe or uspp_tool.py, for .spp files")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="Answer requests from another program")
    for name in Session.COMMANDS[:-1]:  # Closing means nothing to a single command.
        function = getattr(Session, name)
        command = commands.add_parser(name, help=function.__doc__)
        for option in list(inspect.signature(function).parameters.values())[1:]:
            required, kind = option.default is option.empty, option.annotation
            settings = dict(action="store_true") if kind is bool else dict(type=_value, nargs="+") if kind is tuple else dict(
                type=_value if kind is object else kind)
            command.add_argument(option.name if required else "--" + option.name.replace("_", "-"),
                                 **settings, **{} if required else dict(default=option.default))
    options = vars(parser.parse_args(arguments))
    name, tool = options.pop("command"), options.pop("tool")
    session = Session(Converter(tool) if tool else None)
    try:
        if name == "serve":
            serve(session, sys.stdin.buffer, sys.stdout.buffer)
            return 0
        result = getattr(session, name)(**options)
    except (USPPError, OSError, ValueError, LookupError, TypeError) as error:
        print(json.dumps(describe(error)), file=sys.stderr)
        return 2
    finally:
        session.close()
    print(json.dumps(result, indent=2))
    return int(isinstance(result, dict) and bool(result.get("problems") or result.get("blockers")))


if __name__ == "__main__":
    sys.exit(main())
