"""Callsigns: short agent names such as ``oc1`` or ``cc2``.

A callsign is ``<code><n>``: the code of the agent's kind, and the smallest
positive integer no live agent uses with that code. Every unnamed live agent
gets one as soon as Herdr reports it, whatever registered it (native
detection, a hook, this reporter, another plugin). A named agent keeps its
name, callsign or not. The numbering rule comes from the herdr-callsign
skill's ``name-all.sh``; Claude's code here is ``cc`` (the skill used ``cl``).

Speed: a watcher thread holds one ``events.subscribe`` connection and runs a
naming pass on each ``pane.agent_detected`` event (and once after each
(re)subscription, for agents that were already there).

Phantoms: after a live handoff, Herdr 0.9.5 shows an agent in every pane that
still carries a hook's session record, even when only a shell runs there
(after a server restart it starts a real ``claude --resume <id>`` instead).
Before a rename the agent's process is looked up in the pane (foreground,
then the process tree, as for reports); an agent whose process is missing is
not named. A failed lookup does not block the name. Phantoms, panes in a
rename cooldown and panes whose names kept being taken are retried every
30 s while the event stream is quiet.

Verified on Herdr 0.9.5:
- ``herdr agent start <name>`` sets the name before Herdr sends
  ``pane.agent_detected``, so a named start is never renamed.
- A rename sends no event. A release clears the name and sends
  ``pane.agent_detected`` with ``released: true``.
- A name survives ``report-agent`` state updates.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from .herdr import HerdrError, HerdrUnavailable
from .kinds import process_matches

log = logging.getLogger("asr")

DEFAULT_CODES: Dict[str, str] = {
    "opencode": "oc",
    "codex": "cx",
    "claude": "cc",
    "grok": "gk",
    "agy": "ag",
}

# Herdr agent names: [a-z][a-z0-9_-]{0,31}. Leave room for the number.
CODE_RE = re.compile(r"[a-z][a-z0-9_-]{0,27}")
KIND_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}")

Rename = Tuple[str, str, str]  # (pane id, kind, callsign)


def plan(agents: Iterable[Dict[str, Any]], codes: Dict[str, str], skip: Iterable[str] = (),
         reserved: Iterable[str] = ()) -> List[Rename]:
    """Callsigns for every unnamed agent whose kind has a code, in list
    order, never reusing a live name or one in ``reserved``."""
    agents = list(agents)
    skip = set(skip)
    used: Set[str] = {a["name"] for a in agents if isinstance(a.get("name"), str) and a["name"]}
    used.update(reserved)
    out: List[Rename] = []
    for a in agents:
        kind, pane = a.get("agent"), a.get("pane_id")
        if a.get("name") or not isinstance(kind, str) or not pane or pane in skip:
            continue
        code = codes.get(kind)
        if not code:
            continue
        n = 1
        while f"{code}{n}" in used:
            n += 1
        name = f"{code}{n}"
        used.add(name)
        out.append((pane, kind, name))
    return out


# present(pane_id, kind): True when the agent's process runs in the pane,
# False when it does not (a phantom), None when that cannot be checked.
PresenceCheck = Callable[[str, str], Optional[bool]]


class ProcessPresence:
    """A presence check from ``pane.process_info`` and ``ps``. A kind without
    ``[process_names]`` entries is looked up by its own name.

    One ``ps`` snapshot per naming pass (``new_pass``), taken when first
    needed, so an agent that started just before the event is in it. A failed
    snapshot is not kept."""

    def __init__(self, herdr: Any, process_names: Dict[str, Tuple[str, ...]],
                 snapshot: Callable[[], Any]) -> None:
        self.herdr = herdr
        self.process_names = process_names
        self.snapshot = snapshot
        self._table: Any = None

    def new_pass(self) -> None:
        self._table = None

    def _procs(self) -> Any:
        if self._table is None:
            self._table = self.snapshot()
        return self._table

    def __call__(self, pane_id: str, kind: str) -> Optional[bool]:
        names = tuple(self.process_names.get(kind) or (kind,))
        try:
            info = self.herdr.process_info(pane_id)
        except HerdrError:
            return None
        if any(process_matches(argv, names) for argv in info.foreground):
            return True
        roots = [pid for pid in [info.shell_pid, *info.foreground_pids] if pid]
        procs = self._procs() if roots else None
        if procs is None:
            return None
        return procs.find(roots, names) is not None


def agent_process_check(herdr: Any, process_names: Dict[str, Tuple[str, ...]],
                        snapshot: Callable[[], Any]) -> ProcessPresence:
    return ProcessPresence(herdr, process_names, snapshot)


def is_new_agent(msg: Dict[str, Any]) -> bool:
    data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
    return (data.get("type") == "pane_agent_detected" and bool(data.get("agent"))
            and not data.get("released"))


class Namer:
    """Naming passes, one at a time (a lock guards them)."""

    TAKEN_LIMIT = 3         # names taken this often for one pane: try that pane again later
    COOLDOWN_S = 60.0       # a pane whose rename failed otherwise waits this long

    def __init__(self, herdr: Any, codes: Dict[str, str],
                 can_mutate: Callable[[], bool] = lambda: True,
                 clock: Callable[[], float] = time.monotonic,
                 present: Optional[PresenceCheck] = None) -> None:
        self.herdr = herdr
        self.codes = dict(codes)
        self.can_mutate = can_mutate
        self.clock = clock
        self.present = present
        self.lock = threading.Lock()
        self._cooldown: Dict[str, float] = {}
        # Unnamed agents whose process is missing: pane id -> kind.
        self.phantoms: Dict[str, str] = {}
        # Panes whose names kept being taken in the last pass.
        self.deferred: Set[str] = set()

    def pending(self) -> bool:
        """Something to retry later without a new event: phantoms, panes in a
        rename cooldown, or panes whose names kept being taken."""
        return bool(self.phantoms or self._cooldown or self.deferred)

    def name_all(self) -> List[Rename]:
        """Name every unnamed agent. Returns the renames made. Raises
        HerdrUnavailable when the server cannot be reached."""
        if not self.codes:
            return []
        with self.lock:
            return self._pass()

    def _pass(self) -> List[Rename]:
        now = self.clock()
        self._cooldown = {p: until for p, until in self._cooldown.items() if until > now}
        self.deferred = set()
        if hasattr(self.present, "new_pass"):
            self.present.new_pass()
        skip: Set[str] = set(self._cooldown)
        # Names Herdr called taken although no live agent shows them (e.g. a
        # pending `agent start <name>`): the next try takes the next number.
        taken_names: Set[str] = set()
        taken: Dict[str, int] = {}
        done: List[Rename] = []
        first = True
        # Every step adds a pane to `skip` or counts a taken name for one pane
        # (at most TAKEN_LIMIT each before it is skipped), so this ends.
        for _ in range(500):
            if not self.can_mutate():
                break
            agents = self.herdr.list_agents()
            if first:  # forget phantoms that were named, replaced or closed
                unnamed = {(a.get("pane_id"), a.get("agent")) for a in agents if not a.get("name")}
                self.phantoms = {p: k for p, k in self.phantoms.items() if (p, k) in unnamed}
                first = False
            steps = plan(agents, self.codes, skip, taken_names)
            if not steps:
                break
            pane, kind, name = steps[0]
            if self.present is not None and self.present(pane, kind) is False:
                skip.add(pane)
                if self.phantoms.get(pane) != kind:
                    log.info("callsign: %s %s not named: no %s process in the pane "
                             "(an agent Herdr restored from a session record)", pane, kind, kind)
                self.phantoms[pane] = kind
                continue
            # Last check right before the rename (agent.rename has no
            # precondition): the agent may have been named or replaced.
            current = self.herdr.get_agent(pane)
            if current is None or current.get("name") or current.get("agent") != kind:
                skip.add(pane)
                continue
            if not self.can_mutate():
                break
            try:
                self.herdr.rename_agent(pane, name)
            except HerdrError as exc:
                if exc.code == "agent_name_taken":
                    taken_names.add(name)
                    taken[pane] = taken.get(pane, 0) + 1
                    if taken[pane] >= self.TAKEN_LIMIT:
                        log.warning("callsign: %s: name taken %d times; trying this pane again later",
                                    pane, taken[pane])
                        skip.add(pane)
                        self.deferred.add(pane)
                    continue
                skip.add(pane)
                if exc.code != "agent_not_found":
                    self._cooldown[pane] = now + self.COOLDOWN_S
                    log.warning("callsign: %s: rename to %s failed (%s)", pane, name, exc.code)
                continue
            log.info("callsign: %s %s named %s", pane, kind, name)
            self.phantoms.pop(pane, None)
            done.append((pane, kind, name))
            skip.add(pane)
        return done


class CallsignWatch(threading.Thread):
    """Name new agents as soon as Herdr reports them.

    Private names avoid threading.Thread internals (Python 3.9 has
    ``Thread._stop``; shadowing it breaks ``join`` and ``is_alive``)."""

    SUBSCRIPTIONS = [{"type": "pane.agent_detected"}]

    def __init__(self, namer: Namer, herdr: Any, stop: Callable[[], bool],
                 sleep: Callable[[float], None] = time.sleep,
                 fallback_interval_s: float = 2.0, max_backoff_s: float = 10.0,
                 recheck_s: float = 30.0, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(name="asr-callsigns", daemon=True)
        self.namer = namer
        self.herdr = herdr
        self._should_stop = stop
        self._sleep = sleep
        self._clock = clock
        self.fallback_interval_s = fallback_interval_s
        self.max_backoff_s = max_backoff_s
        # A phantom pane may get a real agent without a new event (the pane
        # already shows that kind), and cooldowns expire silently: look again
        # this often while the namer has something pending.
        self.recheck_s = recheck_s
        self._last_pass: Optional[float] = None
        self.subscribed = False

    def run(self) -> None:
        try:
            self._watch()
        except Exception:  # noqa: BLE001 - never take the reporter down
            log.exception("callsign watcher failed; callsigns stop until the reporter restarts")

    def _watch(self) -> None:
        backoff = 0.0
        while not self._should_stop():
            try:
                stream = self.herdr.subscribe(self.SUBSCRIPTIONS)
            except HerdrUnavailable:
                backoff = min(max(1.0, backoff * 2), self.max_backoff_s)
                self._pause(backoff)
                continue
            except HerdrError as exc:
                log.warning("callsign: events.subscribe refused (%s); naming agents every %.0f s instead",
                            exc.code, self.fallback_interval_s)
                self._poll_until_stopped()
                return
            backoff = 0.0
            with stream:
                self.subscribed = True
                try:
                    self._naming_pass()  # agents that were there before this subscription
                    while not self._should_stop():
                        msg = stream.next()
                        if msg and is_new_agent(msg):
                            self._naming_pass()
                        elif msg is None and self._recheck_due():
                            self._naming_pass()
                except HerdrUnavailable:
                    pass  # server stopping or handing off; resubscribe
                finally:
                    self.subscribed = False
            if not self._should_stop():
                backoff = 1.0
                self._pause(backoff)

    def _recheck_due(self) -> bool:
        return self.namer.pending() and (
            self._last_pass is None or self._clock() - self._last_pass >= self.recheck_s)

    def _naming_pass(self) -> None:
        self._last_pass = self._clock()
        try:
            self.namer.name_all()
        except HerdrUnavailable:
            raise
        except HerdrError as exc:
            log.warning("callsign: naming pass failed (%s)", exc.code)

    def _poll_until_stopped(self) -> None:
        while not self._should_stop():
            try:
                self._naming_pass()
            except HerdrUnavailable:
                pass
            self._pause(self.fallback_interval_s)

    def _pause(self, seconds: float) -> None:
        left = seconds
        while left > 0 and not self._should_stop():
            step = min(0.1, left)
            self._sleep(step)
            left -= step


def parse_codes(raw: Any, warnings: List[str]) -> Dict[str, str]:
    """``[callsign_codes]``: kind = code entries on top of the defaults; an
    empty code leaves that kind unnamed."""
    codes = dict(DEFAULT_CODES)
    if raw is None:
        return codes
    if not isinstance(raw, dict):
        warnings.append("callsign_codes: expected a table of kind = \"code\", using defaults")
        return codes
    for kind, code in raw.items():
        kind = str(kind).strip().lower()
        if kind in ("antigravity", "antigravity-cli"):
            kind = "agy"
        if not KIND_RE.fullmatch(kind):
            warnings.append(f"callsign_codes.{kind}: invalid kind ignored")
            continue
        if code == "":
            codes.pop(kind, None)
            continue
        if not (isinstance(code, str) and CODE_RE.fullmatch(code)):
            warnings.append(f"callsign_codes.{kind}: {code!r} is not a code like \"oc\" "
                            "(lowercase letter, then letters, digits, '-' or '_'); ignored")
            continue
        codes[kind] = code
    return codes


def describe(codes: Dict[str, str]) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(codes.items())) or "none"


__all__ = ["DEFAULT_CODES", "plan", "is_new_agent", "ProcessPresence", "agent_process_check", "Namer",
           "CallsignWatch", "parse_codes", "describe"]
