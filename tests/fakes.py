"""Test doubles that model Herdr 0.9.5 behaviour measured on a live server.

Registration rules the fake reproduces (verified with an isolated server):
* a report whose seq is not above the source's previous seq is ignored;
* a report with the same label as a native detection overrides it;
* a report with a different label than a native detection is ignored;
* a report from a second source takes over the pane;
* a pane carrying an agent session recorded by a hook ignores every report
  (from any source, even the hook's own) while releases still apply;
* a release only clears the registration if source and label match;
  otherwise it is a silent no-op; like a report it is ignored when its seq is
  not above the source's previous one.

Agent names (also measured): unique among live agents; a release clears the
name; a name belongs to the occupant, so another kind in the pane has none.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from agent_screen_reporter.classify import Classification  # noqa: E402
from agent_screen_reporter.herdr import HerdrError, HerdrUnavailable, PaneView, ProcessInfo  # noqa: E402
from agent_screen_reporter.procs import Proc, ProcessTable  # noqa: E402


@dataclass
class FakePane:
    pane_id: str
    terminal_id: str
    title: Optional[str] = None
    label: Optional[str] = None
    native: Optional[str] = None          # agent Herdr detects by itself
    native_status: str = "idle"
    session_source: Optional[str] = None
    cwd: Optional[str] = None
    screen: str = ""
    shell_pid: int = 0
    foreground: List[List[str]] = field(default_factory=list)
    foreground_pgid: Optional[int] = None


class FakeHerdr:
    def __init__(self) -> None:
        self.socket_path = "/tmp/fake-herdr.sock"
        self.timeout = 5.0
        self.panes: Dict[str, FakePane] = {}
        self.regs: Dict[str, Dict[str, str]] = {}
        self.last_seq: Dict[Tuple[str, str], int] = {}
        self.calls: List[tuple] = []
        self.down = False
        self.ping_failures = 0
        self.process_info_failures = 0     # next N process_info calls raise HerdrError
        self.read_failures = set()         # pane ids whose read_detection raises
        self.unsendable = set()            # pane ids release_many_api cannot send
        self.names: Dict[str, Tuple[str, str]] = {}   # pane id -> (kind, name)
        self.reserved_names = set()        # taken without a live agent (pending `agent start <name>`)
        self.events: List[dict] = []       # messages the next subscription stream delivers
        self.subscribe_error: Optional[HerdrError] = None

    # -- setup helpers
    def add(self, pane: FakePane) -> FakePane:
        self.panes[pane.pane_id] = pane
        return pane

    def move(self, old: str, new: str) -> None:
        pane = self.panes.pop(old)
        pane.pane_id = new
        self.panes[new] = pane
        if old in self.regs:
            self.regs[new] = self.regs.pop(old)

    def handoff(self, keep_registrations: bool = False) -> None:
        """What a Herdr 0.9.5 live handoff did on a real server: new terminal
        ids, same pane ids, report-agent registrations and titles dropped."""
        for pane in self.panes.values():
            pane.terminal_id += "-h"
            pane.title = None
        if not keep_registrations:
            self.regs.clear()

    def _check(self) -> None:
        if self.down:
            raise HerdrUnavailable("fake: server down")

    def view(self, pane_id: str) -> PaneView:
        fp = self.panes[pane_id]
        reg = self.regs.get(pane_id)
        if reg:
            agent, status = reg["agent"], reg["state"]
        elif fp.native:
            agent, status = fp.native, fp.native_status
        else:
            agent, status = None, "unknown"
        return PaneView(
            pane_id=pane_id, terminal_id=fp.terminal_id, agent=agent, agent_status=status,
            label=fp.label, title=fp.title, title_stripped=fp.title, cwd=fp.cwd,
            session_source=fp.session_source,
        )

    # -- reads
    def ping(self) -> dict:
        if self.ping_failures > 0:
            self.ping_failures -= 1
            raise HerdrUnavailable("fake: not ready")
        self._check()
        return {"type": "pong"}

    def list_panes(self) -> List[PaneView]:
        self._check()
        return [self.view(pid) for pid in self.panes]

    def get_pane(self, pane_id: str) -> PaneView:
        self._check()
        if pane_id not in self.panes:
            raise HerdrError("pane_not_found", pane_id)
        return self.view(pane_id)

    def read_detection(self, pane_id: str) -> str:
        self._check()
        if pane_id not in self.panes:
            raise HerdrError("pane_not_found", pane_id)
        if pane_id in self.read_failures:
            raise HerdrUnavailable("fake: read failed")
        self.calls.append(("read", pane_id))
        return self.panes[pane_id].screen

    def process_info(self, pane_id: str) -> ProcessInfo:
        self._check()
        if pane_id not in self.panes:
            raise HerdrError("pane_not_found", pane_id)
        if self.process_info_failures > 0:
            self.process_info_failures -= 1
            raise HerdrError("internal_error", "fake: process_info failed")
        fp = self.panes[pane_id]
        return ProcessInfo(shell_pid=fp.shell_pid or None,
                           foreground_pgid=fp.foreground_pgid if fp.foreground_pgid is not None else fp.shell_pid,
                           foreground=[list(a) for a in fp.foreground],
                           foreground_pids=[fp.shell_pid] if fp.shell_pid else [])

    # -- mutations (Herdr semantics)
    def report_agent(self, pane_id, source, agent, state, seq, message=None, timeout=None) -> None:
        self._check()
        self.calls.append(("report", pane_id, source, agent, state))
        if pane_id not in self.panes:
            raise HerdrError("pane_not_found", pane_id)
        if seq <= self.last_seq.get((pane_id, source), -1):
            return
        self.last_seq[(pane_id, source)] = seq
        fp = self.panes[pane_id]
        if fp.session_source:
            return  # a recorded agent session: Herdr 0.9.5 ignores every report here
        if fp.native and fp.native != agent and pane_id not in self.regs:
            return
        self.regs[pane_id] = {"source": source, "agent": agent, "state": state}

    def release_agent(self, pane_id, source, agent, seq, timeout=None) -> None:
        self._check()
        self.calls.append(("release", pane_id, source, agent))
        if pane_id not in self.panes:
            raise HerdrError("pane_not_found", pane_id)
        if seq <= self.last_seq.get((pane_id, source), -1):
            return
        self.last_seq[(pane_id, source)] = seq
        reg = self.regs.get(pane_id)
        if reg and reg["source"] == source and reg["agent"] == agent:
            del self.regs[pane_id]
            self.names.pop(pane_id, None)

    def release_many_api(self, releases, wait_s):
        sent = []
        for r in releases:
            if self.down or r["pane_id"] in self.unsendable:
                continue
            self.calls.append(("api-release", r["pane_id"], r["source"], r["agent"]))
            self.release_agent(r["pane_id"], r["source"], r["agent"], r["seq"])
            self.calls.pop()  # record it once, as "api-release"
            sent.append(r["pane_id"])
        return sent, len(sent)

    # -- agents and names
    def _agent(self, pane_id: str) -> Optional[dict]:
        if pane_id not in self.panes:
            return None
        v = self.view(pane_id)
        if not v.agent:
            return None
        kind, name = self.names.get(pane_id, (None, None))
        return {"pane_id": pane_id, "agent": v.agent, "name": name if kind == v.agent else None,
                "agent_status": v.agent_status}

    def list_agents(self) -> List[dict]:
        self._check()
        self.calls.append(("list_agents",))
        return [a for a in (self._agent(p) for p in list(self.panes)) if a]

    def get_agent(self, target: str) -> Optional[dict]:
        self._check()
        return self._agent(target)

    def rename_agent(self, target: str, name: str) -> dict:
        self._check()
        self.calls.append(("rename", target, name))
        agent = self._agent(target)
        if agent is None:
            raise HerdrError("agent_not_found", target)
        live = {a["name"] for a in self.list_agents() if a["pane_id"] != target and a["name"]}
        self.calls.pop()  # list_agents above is internal
        if name in live or name in self.reserved_names:
            raise HerdrError("agent_name_taken", name)
        self.names[target] = (agent["agent"], name)
        return dict(agent, name=name)

    def subscribe(self, subscriptions, read_timeout=1.0) -> "FakeStream":
        self._check()
        if self.subscribe_error:
            raise self.subscribe_error
        self.calls.append(("subscribe", tuple(s["type"] for s in subscriptions)))
        return FakeStream(self)

    # -- assertions
    def mutations(self, kind: Optional[str] = None) -> List[tuple]:
        names = ("report", "release") if kind is None else (kind,)
        return [c for c in self.calls if c[0] in names]


class FakeStream:
    """Delivers ``FakeHerdr.events`` in order (a callable is called when its
    turn comes and delivers what it returns; "CLOSE" closes the stream), then
    nothing (None) until the fake goes down."""

    def __init__(self, herdr: FakeHerdr) -> None:
        self.herdr = herdr
        self.closed = False

    def next(self, timeout=None):
        if self.herdr.down or self.closed:
            raise HerdrUnavailable("fake: event stream closed")
        if self.herdr.events:
            msg = self.herdr.events.pop(0)
            if callable(msg):  # a step that changes the fake, then returns the event
                msg = msg()
            if msg == "CLOSE":
                raise HerdrUnavailable("fake: event stream closed")
            return msg
        time.sleep(0.001)
        return None

    def close(self) -> None:
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def detected(pane_id: str, agent: Optional[str], released: bool = False) -> dict:
    data = {"type": "pane_agent_detected", "pane_id": pane_id, "workspace_id": pane_id.split(":")[0],
            "agent": agent}
    if released:
        data["released"] = True
    return {"event": "pane_agent_detected", "data": data}


class FakeClassifier:
    """Screen text ``STATE:<state>[:<rule>]`` classifies as that state."""

    def __init__(self) -> None:
        self.calls: List[Tuple[str, str]] = []

    def classify(self, kind: str, text: str) -> Classification:
        self.calls.append((kind, text))
        if kind == "unknown":
            return Classification("unknown", None, "unknown_kind")
        if text.startswith("SKIP"):
            return Classification("unknown", "viewer", None, skip_update=True)
        if text.startswith("STATE:"):
            parts = text.split(":")
            return Classification(parts[1], parts[2] if len(parts) > 2 else f"{parts[1]}_rule", None)
        return Classification("idle", None, "default_known_agent_idle_fallback")


def table(*procs: Tuple[int, int, str]) -> ProcessTable:
    return ProcessTable(Proc(pid, ppid, cmd.split()) for pid, ppid, cmd in procs)


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds
