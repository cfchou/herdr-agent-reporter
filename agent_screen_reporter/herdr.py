"""Thin access layer for Herdr.

Reads (pane list, detection screen, process info, agent list) use the socket
API, one short connection per request, so a server restart or live handoff
only costs the requests that were in flight. Registrations and
classification use the ``herdr`` CLI: ``pane report-agent``,
``pane release-agent`` and ``agent explain --file``. Shutdown releases go
over the socket in one batch (see ``release_many_api``). Callsigns use
``agent.rename`` and one long-lived ``events.subscribe`` connection.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


class HerdrUnavailable(RuntimeError):
    """The server cannot be reached right now (stopped, restarting, handoff)."""


# Error codes meaning "no server answers right now" (socket API and CLI).
UNAVAILABLE_CODES = {"server_unavailable", "server_not_running"}


class HerdrError(RuntimeError):
    """The server answered with an error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass
class PaneView:
    pane_id: str
    terminal_id: str
    workspace_id: str = ""
    tab_id: str = ""
    agent: Optional[str] = None
    agent_status: str = "unknown"
    label: Optional[str] = None
    title: Optional[str] = None
    title_stripped: Optional[str] = None
    cwd: Optional[str] = None
    session_source: Optional[str] = None

    @classmethod
    def from_api(cls, p: Dict[str, Any]) -> "PaneView":
        session = p.get("agent_session") or {}
        return cls(
            pane_id=p["pane_id"],
            terminal_id=p.get("terminal_id", ""),
            workspace_id=p.get("workspace_id", ""),
            tab_id=p.get("tab_id", ""),
            agent=p.get("agent"),
            agent_status=p.get("agent_status") or "unknown",
            label=p.get("label"),
            title=p.get("terminal_title"),
            title_stripped=p.get("terminal_title_stripped"),
            cwd=p.get("cwd"),
            session_source=session.get("source"),
        )


@dataclass
class ProcessInfo:
    shell_pid: Optional[int] = None
    foreground_pgid: Optional[int] = None
    foreground: List[List[str]] = field(default_factory=list)  # argv lists
    foreground_pids: List[int] = field(default_factory=list)

    @classmethod
    def from_api(cls, d: Dict[str, Any]) -> "ProcessInfo":
        procs = d.get("foreground_processes") or []
        return cls(
            shell_pid=d.get("shell_pid"),
            foreground_pgid=d.get("foreground_process_group_id"),
            foreground=[list(p.get("argv") or [p.get("argv0") or p.get("name") or ""]) for p in procs],
            foreground_pids=[int(p["pid"]) for p in procs if "pid" in p],
        )


@dataclass
class CliResult:
    returncode: int
    stdout: str
    stderr: str


class Herdr:
    def __init__(
        self,
        socket_path: Optional[str] = None,
        herdr_bin: Optional[str] = None,
        timeout: float = 5.0,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.env = dict(os.environ if env is None else env)
        self.socket_path = socket_path or self.env.get("HERDR_SOCKET_PATH") or _default_socket(self.env)
        # CLI calls must talk to the same server as the socket calls.
        self.env["HERDR_SOCKET_PATH"] = self.socket_path
        self.herdr_bin = herdr_bin or self.env.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"
        self.timeout = timeout
        # Request ids; the callsign thread and the main poll share this object.
        self._ids = 0
        self._ids_lock = threading.Lock()

    def _next_id(self) -> str:
        with self._ids_lock:
            self._ids += 1
            return f"asr:{self._ids}"

    # ------------------------------------------------------------ socket
    def request(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None) -> Dict[str, Any]:
        payload = json.dumps({"id": self._next_id(), "method": method, "params": params or {}}) + "\n"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout or self.timeout)
        try:
            try:
                sock.connect(self.socket_path)
                sock.sendall(payload.encode("utf-8"))
                chunks = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if chunk.endswith(b"\n"):
                        break
            except (OSError, socket.timeout) as exc:
                raise HerdrUnavailable(f"{method}: {exc.__class__.__name__}") from None
        finally:
            sock.close()
        raw = b"".join(chunks)
        if not raw:
            raise HerdrUnavailable(f"{method}: connection closed")
        try:
            reply = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise HerdrUnavailable(f"{method}: malformed reply") from None
        if "error" in reply:
            err = reply["error"] or {}
            code = err.get("code", "error")
            if code in UNAVAILABLE_CODES:
                raise HerdrUnavailable(f"{method}: {code}")
            raise HerdrError(code, err.get("message", ""))
        return reply.get("result") or {}

    def ping(self) -> Dict[str, Any]:
        return self.request("ping", timeout=2.0)

    def list_panes(self) -> List[PaneView]:
        result = self.request("pane.list")
        return [PaneView.from_api(p) for p in result.get("panes", [])]

    def get_pane(self, pane_id: str) -> PaneView:
        return PaneView.from_api(self.request("pane.get", {"pane_id": pane_id}).get("pane") or {"pane_id": pane_id})

    def read_detection(self, pane_id: str) -> str:
        result = self.request("pane.read", {"pane_id": pane_id, "source": "detection"})
        return (result.get("read") or {}).get("text") or ""

    def process_info(self, pane_id: str) -> ProcessInfo:
        result = self.request("pane.process_info", {"pane_id": pane_id})
        return ProcessInfo.from_api(result.get("process_info") or {})

    def list_agents(self) -> List[Dict[str, Any]]:
        """Live agents, from any source; each has ``pane_id``, ``agent`` and ``name``."""
        return list(self.request("agent.list").get("agents") or [])

    def get_agent(self, target: str) -> Optional[Dict[str, Any]]:
        """The agent in a pane, or None when the pane has none (or is gone)."""
        try:
            return self.request("agent.get", {"target": target}).get("agent") or None
        except HerdrError as exc:
            if exc.code == "agent_not_found":
                return None
            raise

    def rename_agent(self, target: str, name: str) -> Dict[str, Any]:
        return self.request("agent.rename", {"target": target, "name": name}).get("agent") or {}

    def subscribe(self, subscriptions: Sequence[Dict[str, Any]], read_timeout: float = 1.0) -> "EventStream":
        """Open a long-lived ``events.subscribe`` connection. Raises
        HerdrUnavailable when no server answers, HerdrError when it refuses."""
        payload = json.dumps({"id": self._next_id(), "method": "events.subscribe",
                              "params": {"subscriptions": list(subscriptions)}}) + "\n"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect(self.socket_path)
            sock.sendall(payload.encode("utf-8"))
        except OSError as exc:
            sock.close()
            raise HerdrUnavailable(f"events.subscribe: {exc.__class__.__name__}") from None
        stream = EventStream(sock, read_timeout)
        try:
            reply = stream.next(timeout=self.timeout)
            if reply is None:
                raise HerdrUnavailable("events.subscribe: no reply")
            if "error" in reply:
                err = reply["error"] or {}
                code = err.get("code", "error")
                if code in UNAVAILABLE_CODES:
                    raise HerdrUnavailable(f"events.subscribe: {code}")
                raise HerdrError(code, err.get("message", ""))
            if not isinstance(reply.get("result"), dict):
                # A malformed or unexpected first line: not subscribed.
                raise HerdrUnavailable("events.subscribe: unexpected reply")
        except BaseException:
            stream.close()
            raise
        return stream

    # --------------------------------------------------------------- CLI
    def cli(self, args: Sequence[str], timeout: Optional[float] = None) -> CliResult:
        try:
            proc = subprocess.run(
                [self.herdr_bin, *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout or self.timeout,
                env=self.env,
                check=False,
            )
        except FileNotFoundError:
            raise HerdrUnavailable(f"herdr binary not found: {self.herdr_bin}") from None
        except subprocess.TimeoutExpired:
            raise HerdrUnavailable(f"herdr {' '.join(args[:2])}: timeout") from None
        return CliResult(
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )

    def _cli_checked(self, args: Sequence[str], timeout: Optional[float] = None) -> Dict[str, Any]:
        res = self.cli(args, timeout=timeout)
        if res.returncode != 0:
            err = _parse_error(res.stderr) or _parse_error(res.stdout)
            if err:
                if err.code in UNAVAILABLE_CODES:
                    raise HerdrUnavailable(err.code)
                raise err
            raise HerdrError("cli_failed", f"herdr {' '.join(args[:2])} exited {res.returncode}")
        try:
            return json.loads(res.stdout) if res.stdout.strip() else {}
        except ValueError:
            return {}

    def report_agent(self, pane_id: str, source: str, agent: str, state: str, seq: int,
                     message: Optional[str] = None, timeout: Optional[float] = None) -> None:
        args = ["pane", "report-agent", pane_id, "--source", source, "--agent", agent,
                "--state", state, "--seq", str(seq)]
        if message:
            args += ["--message", message]
        self._cli_checked(args, timeout=timeout)

    def release_agent(self, pane_id: str, source: str, agent: str, seq: int,
                      timeout: Optional[float] = None) -> None:
        self._cli_checked(
            ["pane", "release-agent", pane_id, "--source", source, "--agent", agent, "--seq", str(seq)],
            timeout=timeout,
        )

    def release_many_api(self, releases: Sequence[Dict[str, Any]], wait_s: float) -> Tuple[List[str], int]:
        """Send several ``pane.release_agent`` requests at once, then collect
        replies for up to ``wait_s``. Returns how many were confirmed.

        Used at shutdown: after SIGHUP Herdr allows about 0.5 s before it kills
        the pane's process group (and any CLI child with it), and it answers
        slowly while tearing the pane down. A request that was sent but not yet
        answered is still applied when Herdr reads it (observed on 0.9.5), so
        everything is sent first and waiting comes last.

        Returns (pane ids whose request was sent, number confirmed)."""
        import select

        pending = []
        sent: List[str] = []
        for params in releases:
            line = json.dumps({"id": self._next_id(), "method": "pane.release_agent", "params": dict(params)}) + "\n"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(0.2)
            try:
                sock.connect(self.socket_path)
                sock.sendall(line.encode("utf-8"))
                pending.append(sock)
                sent.append(str(params.get("pane_id")))
            except OSError:
                sock.close()
        confirmed = 0
        deadline = time.monotonic() + max(0.0, wait_s)
        try:
            while pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                ready, _, _ = select.select(pending, [], [], left)
                for sock in ready:
                    try:
                        data = sock.recv(65536)
                    except OSError:
                        data = b""
                    if data and b'"result"' in data:
                        confirmed += 1
                    pending.remove(sock)
                    sock.close()
        finally:
            for sock in pending:  # unanswered: Herdr still reads what was sent
                sock.close()
        return sent, confirmed

    def explain_file(self, path: str, agent: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        res = self.cli(["agent", "explain", "--file", path, "--agent", agent, "--json"], timeout=timeout)
        if res.returncode != 0:
            err = _parse_error(res.stderr) or _parse_error(res.stdout)
            raise err or HerdrError("explain_failed", f"exit {res.returncode}")
        try:
            return json.loads(res.stdout)
        except ValueError:
            raise HerdrError("explain_failed", "non-JSON output") from None


class EventStream:
    """One ``events.subscribe`` connection: newline-delimited JSON messages."""

    def __init__(self, sock: socket.socket, read_timeout: float = 1.0) -> None:
        self._sock = sock
        self._buf = b""
        self.read_timeout = read_timeout

    def next(self, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """The next message, or None when nothing arrives within the timeout.
        Raises HerdrUnavailable when the server closes the connection."""
        self._sock.settimeout(self.read_timeout if timeout is None else timeout)
        while b"\n" not in self._buf:
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                return None
            except OSError as exc:
                raise HerdrUnavailable(f"event stream: {exc.__class__.__name__}") from None
            if not chunk:
                raise HerdrUnavailable("event stream closed")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        try:
            msg = json.loads(line.decode("utf-8"))
        except ValueError:
            return {}
        return msg if isinstance(msg, dict) else {}

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def __enter__(self) -> "EventStream":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def _parse_error(text: str) -> Optional[HerdrError]:
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text.splitlines()[0])
    except ValueError:
        return None
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return None
    return HerdrError(err.get("code", "error"), err.get("message", ""))


def _default_socket(env: Dict[str, str]) -> str:
    base = env.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "herdr", "herdr.sock")
