"""herdr.py: socket framing, error mapping, batch release, CLI env."""

import json
import os
import shutil
import socket
import tempfile
import threading
import unittest

from tests.fakes import ROOT  # noqa: F401  (sys.path)
from agent_screen_reporter.herdr import CliResult, Herdr, HerdrError, HerdrUnavailable


class FakeServer:
    """A one-thread unix socket server; `handler(request) -> reply dict or None`
    (None: read the request, never answer)."""

    def __init__(self, handler):
        self.dir = tempfile.mkdtemp(prefix="asr")
        self.path = os.path.join(self.dir, "h.sock")
        self.handler = handler
        self.requests = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(16)
        self.held = []
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            data = b""
            while not data.endswith(b"\n"):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            req = json.loads(data.decode())
            self.requests.append(req)
            reply = self.handler(req)
            if reply is None:
                self.held.append(conn)  # keep it open, never answer
                continue
            reply["id"] = req["id"]
            conn.sendall((json.dumps(reply) + "\n").encode())
            conn.close()

    def close(self):
        self.sock.close()
        for c in self.held:
            c.close()
        shutil.rmtree(self.dir, ignore_errors=True)


def _no_server_path(test):
    d = tempfile.mkdtemp(prefix="asr")
    test.addCleanup(shutil.rmtree, d, True)
    return os.path.join(d, "none.sock")


class RequestTests(unittest.TestCase):
    def test_result_and_error_mapping(self):
        def handler(req):
            if req["method"] == "ping":
                return {"result": {"type": "pong"}}
            if req["method"] == "pane.list":
                return {"error": {"code": "server_not_running", "message": "x"}}
            return {"error": {"code": "pane_not_found", "message": "y"}}

        srv = FakeServer(handler)
        try:
            h = Herdr(socket_path=srv.path, env={})
            self.assertEqual(h.ping(), {"type": "pong"})
            with self.assertRaises(HerdrUnavailable):
                h.list_panes()
            with self.assertRaises(HerdrError) as ctx:
                h.read_detection("w1:p1")
            self.assertEqual(ctx.exception.code, "pane_not_found")
        finally:
            srv.close()

    def test_no_server_is_unavailable(self):
        h = Herdr(socket_path=_no_server_path(self), env={})
        with self.assertRaises(HerdrUnavailable):
            h.ping()


class ReleaseManyTests(unittest.TestCase):
    def test_sent_and_confirmed_are_separate(self):
        srv = FakeServer(lambda req: None if req["params"]["pane_id"] == "w1:p2" else {"result": {"type": "ok"}})
        try:
            h = Herdr(socket_path=srv.path, env={})
            sent, confirmed = h.release_many_api(
                [{"pane_id": "w1:p1", "source": "s", "agent": "a", "seq": 1},
                 {"pane_id": "w1:p2", "source": "s", "agent": "a", "seq": 2}], wait_s=0.3)
            self.assertEqual(sorted(sent), ["w1:p1", "w1:p2"])
            self.assertEqual(confirmed, 1)
        finally:
            srv.close()

    def test_nothing_sent_without_server(self):
        h = Herdr(socket_path=_no_server_path(self), env={})
        self.assertEqual(h.release_many_api([{"pane_id": "w1:p1", "source": "s", "agent": "a", "seq": 1}], 0.1),
                         ([], 0))


class CliTests(unittest.TestCase):
    def test_server_not_running_from_cli_is_unavailable(self):
        h = Herdr(socket_path="/tmp/x.sock", env={})
        h.cli = lambda args, timeout=None: CliResult(
            1, "", '{"id":"cli:request","error":{"code":"server_not_running","message":"no herdr server"}}')
        with self.assertRaises(HerdrUnavailable):
            h.release_agent("w1:p1", "s", "a", 1)

    def test_other_cli_errors_stay_errors(self):
        h = Herdr(socket_path="/tmp/x.sock", env={})
        h.cli = lambda args, timeout=None: CliResult(1, '{"error":{"code":"pane_not_found","message":"z"}}', "")
        with self.assertRaises(HerdrError):
            h.report_agent("w1:p1", "s", "a", "idle", 1)

    def test_socket_path_reaches_the_cli_env(self):
        h = Herdr(socket_path="/tmp/other.sock", env={"HERDR_SOCKET_PATH": "/tmp/default.sock"})
        self.assertEqual(h.env["HERDR_SOCKET_PATH"], "/tmp/other.sock")
        self.assertEqual(Herdr(env={"XDG_CONFIG_HOME": "/cfg"}).socket_path, "/cfg/herdr/herdr.sock")


if __name__ == "__main__":
    unittest.main()
