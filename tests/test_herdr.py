"""herdr.py: socket framing, error mapping, batch release, CLI env."""

import json
import os
import shutil
import socket
import tempfile
import threading
import unittest

from tests.fakes import ROOT  # noqa: F401  (sys.path)
from agent_screen_reporter.herdr import CliResult, EventStream, Herdr, HerdrError, HerdrUnavailable


class FakeServer:
    """A one-thread unix socket server; `handler(request) -> reply dict or None`
    (None: read the request, never answer). A list of dicts is sent as one
    line each (the first carries the request id), then the connection closes;
    ("hold", list) sends the lines and keeps the connection open."""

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
            hold = isinstance(reply, tuple)
            lines = reply[1] if hold else reply if isinstance(reply, list) else [reply]
            lines[0]["id"] = req["id"]
            conn.sendall("".join(json.dumps(line) + "\n" for line in lines).encode())
            if hold:
                self.held.append(conn)
            else:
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


class AgentTests(unittest.TestCase):
    def test_list_get_rename(self):
        agent = {"pane_id": "w1:p1", "agent": "codex", "name": None}

        def handler(req):
            m, params = req["method"], req["params"]
            if m == "agent.list":
                return {"result": {"type": "agent_list", "agents": [agent]}}
            if m == "agent.get":
                if params["target"] == "w1:p1":
                    return {"result": {"type": "agent_info", "agent": agent}}
                return {"error": {"code": "agent_not_found", "message": "gone"}}
            if m == "agent.rename":
                if params["name"] == "cx1":
                    return {"error": {"code": "agent_name_taken", "message": "used"}}
                return {"result": {"type": "agent_info", "agent": dict(agent, name=params["name"])}}

        srv = FakeServer(handler)
        try:
            h = Herdr(socket_path=srv.path, env={})
            self.assertEqual(h.list_agents(), [agent])
            self.assertEqual(h.get_agent("w1:p1"), agent)
            self.assertIsNone(h.get_agent("w1:p9"))
            with self.assertRaises(HerdrError) as ctx:
                h.rename_agent("w1:p1", "cx1")
            self.assertEqual(ctx.exception.code, "agent_name_taken")
            self.assertEqual(h.rename_agent("w1:p1", "cx2")["name"], "cx2")
            self.assertEqual(srv.requests[-1]["params"], {"target": "w1:p1", "name": "cx2"})
        finally:
            srv.close()


class SubscribeTests(unittest.TestCase):
    def test_stream_delivers_events_then_reports_the_close(self):
        event = {"event": "pane_agent_detected",
                 "data": {"type": "pane_agent_detected", "pane_id": "w1:p1", "agent": "codex"}}
        srv = FakeServer(lambda req: [{"result": {"type": "subscription_started"}}, event])
        try:
            h = Herdr(socket_path=srv.path, env={})
            with h.subscribe([{"type": "pane.agent_detected"}], read_timeout=0.5) as stream:
                self.assertEqual(stream.next(), event)
                with self.assertRaises(HerdrUnavailable):
                    stream.next()
            self.assertEqual(srv.requests[0]["method"], "events.subscribe")
            self.assertEqual(srv.requests[0]["params"], {"subscriptions": [{"type": "pane.agent_detected"}]})
        finally:
            srv.close()

    def test_idle_stream_returns_none(self):
        srv = FakeServer(lambda req: ("hold", [{"result": {"type": "subscription_started"}}]))
        try:
            h = Herdr(socket_path=srv.path, env={})
            with h.subscribe([{"type": "pane.agent_detected"}], read_timeout=0.05) as stream:
                self.assertIsNone(stream.next())
        finally:
            srv.close()

    def test_no_subscription_reply_is_unavailable(self):
        srv = FakeServer(lambda req: None)  # never answers
        try:
            h = Herdr(socket_path=srv.path, env={}, timeout=0.2)
            with self.assertRaises(HerdrUnavailable):
                h.subscribe([{"type": "pane.agent_detected"}])
        finally:
            srv.close()

    def test_unexpected_first_line_is_not_a_subscription(self):
        # Review finding 5.
        for first in ({"result": "started"}, {"type": "subscription_started"}):
            srv = FakeServer(lambda req, first=first: ("hold", [dict(first)]))
            try:
                with self.assertRaises(HerdrUnavailable):
                    Herdr(socket_path=srv.path, env={}).subscribe([{"type": "pane.agent_detected"}])
            finally:
                srv.close()

    def test_refusal_and_no_server(self):
        srv = FakeServer(lambda req: {"error": {"code": "unknown_method", "message": "no"}})
        try:
            with self.assertRaises(HerdrError):
                Herdr(socket_path=srv.path, env={}).subscribe([{"type": "pane.agent_detected"}])
        finally:
            srv.close()
        with self.assertRaises(HerdrUnavailable):
            Herdr(socket_path=_no_server_path(self), env={}).subscribe([{"type": "pane.agent_detected"}])


class EventStreamTests(unittest.TestCase):
    """Review finding 9: framing details, on a socket pair."""

    def setUp(self):
        self.a, self.b = socket.socketpair()
        self.addCleanup(self.a.close)
        self.addCleanup(self.b.close)
        self.stream = EventStream(self.a, read_timeout=0.05)

    def test_partial_line_survives_a_timeout(self):
        self.b.sendall(b'{"event":"pane_agent_det')
        self.assertIsNone(self.stream.next())                   # timeout, half a line kept
        self.b.sendall(b'ected","data":{}}\n{"x":1}\n')
        self.assertEqual(self.stream.next(), {"event": "pane_agent_detected", "data": {}})
        self.assertEqual(self.stream.next(), {"x": 1})            # second line from the same chunk

    def test_malformed_and_non_object_lines_are_empty(self):
        self.b.sendall(b'not json\n[1,2]\n\xff\xfe\n')
        self.assertEqual([self.stream.next() for _ in range(3)], [{}, {}, {}])

    def test_close_is_unavailable(self):
        self.b.close()
        with self.assertRaises(HerdrUnavailable):
            self.stream.next()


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


class RequestIdTests(unittest.TestCase):
    def test_ids_stay_unique_across_threads(self):
        # Review finding 6: the callsign thread and the main poll share one Herdr.
        h = Herdr(socket_path="/tmp/x.sock", env={})
        ids = []

        def take():
            for _ in range(2000):
                ids.append(h._next_id())

        threads = [threading.Thread(target=take) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(ids)), 8000)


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
