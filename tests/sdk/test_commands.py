"""The same commands run once from a shell and many times over `uspp serve`."""
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from uspp.__main__ import serve
from uspp.session import Session, from_json, to_json
from .embedded_fixtures import TOKEN, URL, embedded_archive
from .fixtures import archive_file
from .hbo_fixtures import InlineFixture
from .test_project import model_file, project_file

SOURCE = str(Path(__file__).resolve().parents[2] / "src")


class CommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def run_cli(self, *arguments, code=0):
        environment = {k: v for k, v in os.environ.items() if k != "USPP_TOOL"} | {"PYTHONPATH": SOURCE}
        result = subprocess.run([sys.executable, "-m", "uspp", *map(str, arguments)], capture_output=True, text=True, env=environment)
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout if code < 2 else result.stderr)

    def ask(self, *requests, session=None):
        """Send requests to a server in this process and return its answers."""
        source = io.BytesIO(b"".join(r if isinstance(r, bytes) else json.dumps(r).encode() + b"\n" for r in requests))
        target, session = io.BytesIO(), session or Session()
        serve(session, source, target)
        session.close()
        return [json.loads(line) for line in target.getvalue().splitlines()]

    def test_command_line_lists_reads_edits_and_exports(self):
        source = model_file(self.base)
        self.assertEqual(self.run_cli("info", source, "--verify"), dict(version="12.1", edited=False, problems=[]))
        items = self.run_cli("list", source, "layers")["items"]
        self.assertEqual([item["name"] for item in items], ["Group", "Ink"])
        edited = self.base / "edited.uspp"
        self.run_cli("edit", source, items[1]["$node"], "label", "Retouched", "--output", edited)
        shown = self.run_cli("get", edited, "--node", items[1]["$node"])
        self.assertEqual((shown["known"]["name"], shown["known"]["opacity"], shown["type"]), ("Retouched", .75, "DataLayerColor"))
        self.assertEqual(self.run_cli("get", edited, "--path", "materials", 0, "sceneMaterialName"), "Surface")
        images = embedded_archive(self.base)
        self.assertIn(dict(id="resources/" + TOKEN, kind="image", size=35), self.run_cli("list", images, "assets")["items"])
        self.run_cli("export", images, URL, self.base / "image.bin")
        self.assertEqual((self.base / "image.bin").read_bytes(), b"independent native resource bytes\0\xff")

    def test_command_line_errors_are_json_with_their_own_exit_codes(self):
        source = archive_file(self.base)
        source.write_bytes(source.read_bytes().replace(b"opaque extension", b"broken extension", 1))
        self.assertEqual(self.run_cli("info", source, "--verify", code=1)["problems"][0]["code"], "MEMBER_UNREADABLE")
        self.assertEqual(self.run_cli("info", self.base / "absent.uspp", code=2)["code"], "FileNotFoundError")
        self.assertEqual(self.run_cli("list", source, "everything", code=2)["code"], "ValueError")
        self.assertEqual(self.run_cli("plan", source, "10.1", code=2)["code"], "CONVERTER_MISSING")

    def test_server_keeps_edits_between_requests_and_survives_bad_ones(self):
        file = str(project_file(self.base))
        server = subprocess.Popen([sys.executable, "-m", "uspp", "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  env=os.environ | {"PYTHONPATH": SOURCE})

        def call(method, **params):
            server.stdin.write(json.dumps(dict(jsonrpc="2.0", id=method, method=method, params=dict(file=file, **params))).encode() + b"\n")
            server.stdin.flush()
            reply = json.loads(server.stdout.readline())
            self.assertEqual((reply["jsonrpc"], reply["id"]), ("2.0", method))
            return reply.get("result", reply.get("error"))
        with server:
            layer, = call("list", what="layers")["items"]
            for field, value in (("label", "Retouched"), ("tag", {"$int": str(2**64)}), ("blob", {"$hex": "00ff"})):
                call("edit", node=layer["$node"], field=field, value=value)
            self.assertEqual(call("get", node=layer["$node"], start=0)["known"]["name"], "Retouched")
            self.assertEqual(call("get", path=["layers", 0, "tag"]), {"$int": str(2**64)})
            points = call("get", path=["layers", 0, "stroke", "points"], start=298, count=10)
            self.assertEqual((len(points["items"]), points["more"]), (2, False))
            self.assertEqual(call("get", path=["absent"])["data"]["code"], "KeyError")
            self.assertEqual(call("erase")["code"], -32601)
            self.assertEqual(call("get", wrong=1)["code"], -32602)
            self.assertTrue(call("info")["edited"])
            output = str(self.base / "saved.uspp")
            self.assertEqual(call("save", output=output)["output"], output)
            self.assertEqual(call("save", output=output)["data"]["code"], "OUTPUT_EXISTS")
            call("close")
            self.assertFalse(call("info")["edited"])
            server.stdin.close()
            self.assertEqual(server.wait(10), 0)
        saved = dict(self.run_cli("list", output, "layers", "--full")["items"][0]["fields"])
        self.assertEqual((saved["label"], saved["tag"], saved["blob"]), ("Retouched", {"$int": str(2**64)}, {"$hex": "00ff"}))

    def test_malformed_requests_get_an_answer(self):
        replies = self.ask(b"not json\n", b"[1]\n", {"id": 3}, {"id": 4, "method": "close", "params": [1]}, {"id": 5, "method": "_open", "params": {}},
                           {"id": 6, "method": "close"})
        self.assertEqual([(r["id"], "result" in r) for r in replies], [(None, False), (None, False), (3, False), (4, False), (5, False), (6, True)])

    def test_waiting_and_running_requests_can_be_cancelled(self):
        file = str(project_file(self.base))
        started, session = threading.Event(), Session()

        def slow(file):
            started.set()
            if session.cancel.wait(10):
                session._open(file).layers
        session.info = slow

        class Requests:
            def __iter__(self):
                yield json.dumps(dict(id=1, method="info", params=dict(file=file)))
                yield json.dumps(dict(id=2, method="list", params=dict(file=file, what="layers")))
                yield json.dumps(dict(id=3, method="list", params=dict(file=file, what="layers")))
                started.wait(10)
                yield json.dumps(dict(method="cancel", params=dict(id=2)))
                yield json.dumps(dict(method="cancel", params=dict(id=1)))
        target = io.BytesIO()
        serve(session, Requests(), target)
        session.close()
        first, second, third = map(json.loads, target.getvalue().splitlines())
        self.assertEqual([first["error"]["data"]["code"], second["error"]["data"]["code"]], ["CANCELLED"] * 2)
        self.assertEqual(third["result"]["items"][0]["name"], "Ink")

    def test_every_value_survives_the_trip_through_json(self):
        values = [None, True, 1.5, "é\udcff", 2**53 - 1, -2**53, 2**200, float("inf"), b"\0\xff", [1, [b"x"]], {"a": {"b": b"c"}},
                  {1: "integer key", "x": 2}, {"$hex": "not bytes"}, {}]
        self.assertEqual(from_json(json.loads(json.dumps(to_json(values)))), values)
        self.assertEqual(to_json(float("nan")), {"$float": "nan"})

    def test_repeated_fields_are_shown_separately(self):
        raw = InlineFixture().build(("Root", [("same", 16, b"one"), ("same", 16, b"two"), ("nan", 1, struct.pack("<f", float("nan")))]))
        file = archive_file(self.base, datasets={"paint/document.bin": dict(data_file="d.bin")}, members={"d.bin": raw})
        self.assertEqual(self.run_cli("get", file)["fields"], [["same", "one"], ["same", "two"], ["nan", {"$float": "nan"}]])


if __name__ == "__main__":
    unittest.main()
