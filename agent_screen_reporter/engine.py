"""The reporting engine: one poll looks at every pane on the server once.

Per pane, in order:

1. Leave alone any agent registration this source does not own (native
   detection, hook integrations, other plugins).
2. Pick the kind: explicit pane-id mapping, then title, then label. While a
   pane is owned, a running agent process keeps its kind ("sticky").
3. Check process evidence: the agent must be running under the pane, and must
   *not* be the pane's foreground process (then Herdr's own detection sees it).
4. Wait ``claim_after_polls`` polls before the first report on a pane.
5. Classify the detection screen with ``herdr agent explain --file`` (cached
   while the screen is unchanged) and report only when the state changes.

On its first poll a reporter sweeps leftovers: for every pane showing an agent
it did not adopt, it sends ``release-agent`` with this source. Herdr applies a
release only to the source that made the registration (verified on 0.9.5), so
this clears registrations left by a killed or orphaned predecessor and does
nothing to native or other sources' registrations.

Every report and release first checks ``can_mutate`` (the parent-process
watchdog): a reporter whose server went away must not touch registrations,
because its successor uses the same source id.

Ownership is tracked per terminal id (stable across pane moves) with a
pane-id fallback for terminals that vanish in the same poll (a live handoff
renumbers terminals but keeps pane ids). Herdr 0.9.5 drops every
report-agent registration and terminal title during a live handoff; the
reporter re-claims its panes from process evidence. Ownership saved by an
earlier reporter process is adopted only on an exact terminal-id match, so it
never carries across a server restart.
"""

from __future__ import annotations

import hashlib
import logging
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import SOURCE, SUPPORTED_KINDS, UNKNOWN_KIND
from .classify import Classification
from .config import Config
from .herdr import HerdrError, HerdrUnavailable, PaneView
from .kinds import ambiguous_candidates, argv0_matches, names_for, resolve_kind
from .procs import ProcessTable

log = logging.getLogger("asr")

# Herdr silently ignores some reports (it always answers "ok"). After a report
# that did not apply, or registrations that keep vanishing, stop claiming that
# pane for a while instead of re-reporting every poll.
PAUSE_S = 300.0
VANISH_WINDOW_S = 60.0
VANISH_LIMIT = 3


class StopRequested(Exception):
    """Raised inside a poll when a stop signal arrived; tracks stay intact."""


class MutationBlocked(StopRequested):
    """The watchdog forbids further reports/releases (server gone)."""


# Herdr statuses that are consistent with the state this source last reported.
_COMPATIBLE = {
    "idle": {"idle", "done"},
    "working": {"working"},
    "blocked": {"blocked"},
    "unknown": {"unknown"},
}


@dataclass
class Track:
    terminal_id: str
    pane_id: str
    owned: bool = False
    kind: Optional[str] = None      # agent label of our registration
    state: Optional[str] = None     # state we last reported
    rule: Optional[str] = None
    candidate: Optional[str] = None
    candidate_polls: int = 0
    missing_polls: int = 0
    mismatch_polls: int = 0
    text_hash: Optional[str] = None
    cached: Optional[Classification] = None
    proc_kind: Optional[str] = None
    proc_result: str = "n/a"        # present | absent | native | n/a
    proc_checked_at: float = -math.inf
    note: Optional[str] = None
    hint: Optional[str] = None      # kind a predecessor reporter owned here
    sweep_pending: bool = False     # created on the start-up pass, not yet swept
    paused_until: float = -math.inf
    vanishes: List[float] = field(default_factory=list)


@dataclass
class Decision:
    pane_id: str
    action: str                     # report | unchanged | release | pending | skip | none | error
    kind: Optional[str] = None
    reason: str = ""
    state: Optional[str] = None
    rule: Optional[str] = None
    process: str = "n/a"
    note: str = ""


@dataclass
class Engine:
    herdr: Any                      # Herdr-like: list_panes, read_detection, process_info, report_agent, release_agent
    classifier: Any                 # Classifier-like: classify(kind, text) -> Classification
    cfg: Config
    process_snapshot: Callable[[], Optional[ProcessTable]] = lambda: None
    clock: Callable[[], float] = time.monotonic
    wall_ms: Callable[[], int] = lambda: int(time.time() * 1000)
    dry_run: bool = False
    persisted: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    on_owned_change: Optional[Callable[[Dict[str, Dict[str, Any]]], None]] = None
    should_stop: Callable[[], bool] = lambda: False
    can_mutate: Callable[[], bool] = lambda: True
    sweep_leftovers: bool = False
    seq_floor: int = 0                                   # highest seq an earlier run used
    on_seq: Optional[Callable[[int], None]] = None       # persist the high-water mark

    tracks: Dict[str, Track] = field(default_factory=dict)
    _swept: bool = False
    _last_seq: int = 0
    _ps: Optional[ProcessTable] = None
    _ps_loaded: bool = False
    # None until the first save, so a new reporter always overwrites what its
    # predecessor left in the owned file.
    _last_owned: Optional[Dict[str, Dict[str, Any]]] = None
    _hints: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._last_seq = max(self._last_seq, self.seq_floor)
        # Pane ids survive a live handoff, terminal ids and titles do not. What
        # a predecessor owned (by pane id) is a hint: it claims a pane only
        # with process evidence of that same kind under it.
        for entry in self.persisted.values():
            if isinstance(entry, dict) and entry.get("kind") in SUPPORTED_KINDS and entry.get("pane_id"):
                self._hints[entry["pane_id"]] = entry["kind"]

    # ----------------------------------------------------------- helpers
    def next_seq(self) -> int:
        # Herdr ignores a report whose seq is not above the source's last one,
        # including reports from an earlier run of this reporter. Wall-clock
        # milliseconds keep the sequence rising across restarts.
        self._last_seq = max(self._last_seq + 1, self.wall_ms())
        if self.on_seq and not self.dry_run:
            self.on_seq(self._last_seq)  # survives a backwards clock step or a restart
        return self._last_seq

    def owned(self) -> Dict[str, Dict[str, Any]]:
        return {
            t.terminal_id: {"pane_id": t.pane_id, "kind": t.kind, "state": t.state}
            for t in self.tracks.values()
            if t.owned
        }

    def _note(self, t: Track, msg: str, level: int = logging.INFO) -> str:
        if t.note != msg:
            t.note = msg
            log.log(level, "%s: %s", t.pane_id, msg)
        return msg

    def _guard(self) -> None:
        if not self.can_mutate():
            raise MutationBlocked()

    def _ps_table(self) -> Optional[ProcessTable]:
        if not self._ps_loaded:
            self._ps = self.process_snapshot()
            self._ps_loaded = True
        return self._ps

    # -------------------------------------------------------------- poll
    def poll(self) -> List[Decision]:
        panes = self.herdr.list_panes()
        self._ps_loaded = False
        self._ps = None
        decisions: List[Decision] = []
        live_terminals = {p.terminal_id for p in panes}
        # A live handoff gives every terminal a new id but keeps pane ids; a
        # pane move keeps the terminal id but changes the pane id. Match on
        # terminal id first, then on pane id for terminals that vanished.
        orphans = {t.pane_id: t for t in self.tracks.values() if t.terminal_id not in live_terminals}
        seen = set()
        for p in panes:
            if self.should_stop():
                # self.tracks is always complete, so shutdown still sees every
                # registration this source owns.
                raise StopRequested()
            t = self.tracks.get(p.terminal_id)
            if t is None and p.pane_id in orphans:
                # Same pane, new terminal id (live handoff): re-key at once.
                t = orphans.pop(p.pane_id)
                log.debug("%s: terminal id changed (live handoff)", p.pane_id)
                self.tracks.pop(t.terminal_id, None)
                t.terminal_id = p.terminal_id
                self.tracks[t.terminal_id] = t
            if t is None:
                # Store the track before anything changes Herdr or the
                # persisted state, so an interrupted poll loses nothing.
                t = Track(p.terminal_id, p.pane_id)
                t.sweep_pending = self.sweep_leftovers and not self._swept
                self.tracks[p.terminal_id] = t
                self._adopt(t, p)
                hint = self._hints.pop(p.pane_id, None)
                if not t.owned:
                    t.hint = hint
            elif t.pane_id != p.pane_id:
                log.info("%s: pane moved, now %s", t.pane_id, p.pane_id)
                t.pane_id = p.pane_id
            if t.sweep_pending:
                if not t.owned and p.agent:
                    self._sweep(t, p)  # raises on an outage: retried on the next poll
                t.sweep_pending = False
            seen.add(p.terminal_id)
            decisions.append(self._poll_pane(t, p))
        # Prune only after a complete pass over the pane list.
        for terminal_id in [tid for tid in self.tracks if tid not in seen]:
            t = self.tracks.pop(terminal_id)
            if t.owned:
                log.info("%s: pane closed; its %s registration ended with it", t.pane_id, t.kind)
        self._swept = True
        self._persist()
        return decisions

    def _sweep(self, t: Track, p: PaneView) -> None:
        """Release a possible leftover of this source (no-op for anyone else's)."""
        if self.dry_run:
            return
        self._guard()
        try:
            self.herdr.release_agent(p.pane_id, SOURCE, p.agent, self.next_seq())
            log.debug("%s: swept possible leftover %s registration", p.pane_id, p.agent)
        except HerdrUnavailable:
            raise
        except HerdrError as exc:
            log.debug("%s: sweep returned %s", p.pane_id, exc.code)

    def _adopt(self, t: Track, p: PaneView) -> None:
        """Resume a registration left by an earlier run of this reporter on
        the same server (same terminal id, same agent label)."""
        prev = self.persisted.pop(p.terminal_id, None)
        if not prev or p.agent is None or p.agent != prev.get("kind"):
            return
        if p.session_source and p.session_source != SOURCE:
            return
        t.owned = True
        t.kind = prev["kind"]
        t.state = "idle" if p.agent_status == "done" else p.agent_status
        log.info("%s: resumed %s registration from previous run", p.pane_id, t.kind)

    def _poll_pane(self, t: Track, p: PaneView) -> Decision:
        cfg = self.cfg
        kind, reason = resolve_kind(
            p.pane_id, p.title, p.label, cfg.pane_kinds, cfg.title_matching, cfg.label_matching
        )

        # Registrations owned by anyone else are never touched.
        if p.agent is not None and not t.owned:
            t.candidate, t.candidate_polls = None, 0
            note = self._note(t, f"{p.agent} registered by Herdr or another source; leaving it alone", logging.DEBUG)
            return Decision(p.pane_id, "skip", kind, reason, note=note)

        # A hook integration recorded an agent session for this pane. Herdr
        # 0.9.5 then ignores report-agent on the pane from every source while it
        # sees no live agent there (verified), so reporting would only churn.
        if p.session_source and p.session_source != SOURCE:
            if t.owned and p.agent == t.kind:
                # Ours predates the session and can no longer be updated:
                # release it rather than leave a frozen state behind.
                self._release(t, f"{p.session_source} recorded a session here; Herdr ignores further reports")
            elif t.owned:
                return self._yield(t, p, f"{p.session_source} recorded a session; "
                                         f"{p.agent or 'no agent'} registered here now")
            t.candidate, t.candidate_polls = None, 0
            note = self._note(t, f"{p.session_source} recorded an agent session here; Herdr ignores other "
                                 "reports on this pane, so it is left to Herdr")
            return Decision(p.pane_id, "skip", kind, reason, note=note)

        if not t.owned and self.clock() < t.paused_until:
            return Decision(p.pane_id, "pending", kind, reason,
                            note=f"paused for {int(t.paused_until - self.clock())} s: Herdr did not keep our reports")

        if kind == UNKNOWN_KIND and reason in ("title", "label"):
            kind, reason = self._disambiguate(t, p, reason)
        if kind == UNKNOWN_KIND and not cfg.report_unknown:
            kind, reason = None, "unknown-disabled"

        vanished = False
        sticky = t.kind if t.owned else None
        if t.owned:
            if p.agent is None:
                # Cleared outside this reporter (a live handoff drops every
                # report-agent registration); claim again without delay while
                # the evidence remains - unless it keeps happening.
                log.info("%s: our %s registration disappeared", p.pane_id, t.kind)
                now = self.clock()
                t.vanishes = [v for v in t.vanishes if now - v < VANISH_WINDOW_S] + [now]
                if len(t.vanishes) >= VANISH_LIMIT:
                    t.hint, t.owned, t.kind, t.state = t.kind, False, None, None
                    t.vanishes, t.paused_until = [], now + PAUSE_S
                    note = self._note(t, f"registration vanished {VANISH_LIMIT} times in "
                                         f"{int(VANISH_WINDOW_S)} s; pausing claims here for {int(PAUSE_S)} s",
                                      logging.WARNING)
                    return Decision(p.pane_id, "pending", None, reason, note=note)
                t.candidate, t.candidate_polls = t.kind, cfg.claim_after_polls
                t.hint = t.kind  # keep the kind if this poll fails part-way
                t.owned, t.kind, t.state, vanished = False, None, None, True
            elif p.agent != t.kind:
                return self._yield(t, p, f"{p.agent} now registered by another source")
            elif t.state is not None and p.agent_status not in _COMPATIBLE.get(t.state, {t.state}):
                t.mismatch_polls += 1
                if t.mismatch_polls >= 2:
                    return self._yield(t, p, f"status {p.agent_status} is not ours ({t.state}); another source took over")
                # No classify, no report: a same-label report now would take
                # the pane back from whoever changed its status.
                return Decision(p.pane_id, "pending", t.kind, reason, t.state,
                                note="status changed outside this reporter; confirming")
            else:
                t.mismatch_polls = 0

        process, process_kind = "n/a", None
        # Sticky kind: a pane we owned keeps its kind while that agent's
        # process runs, whatever the title says now (spinners, renames, a
        # session called "... - grok") or if it is gone (a handoff resets
        # titles). A predecessor's hint only fills a gap: it applies when
        # nothing else names a kind. An explicit mapping always wins.
        if sticky is None and not t.owned:
            sticky = t.hint
        if (sticky in SUPPORTED_KINDS and kind != sticky and reason != "mapping"
                and (t.owned or kind is None)):
            process, process_kind = self._process_evidence(t, p, sticky), sticky
            if process == "present":
                kind, reason = sticky, "process"
            elif not t.owned and process in ("absent", "native"):
                t.hint = None  # the predecessor's agent is gone (a failed check keeps it)

        if kind is None:
            gone = process in ("absent", "native")
            return self._no_evidence(t, p, reason, process, immediate=gone,
                                     why="agent process exited" if gone else None)

        if t.owned and kind != t.kind:
            self._release(t, f"kind changed to {kind}")
            vanished = False

        if process_kind != kind:
            process = self._process_evidence(t, p, kind)
        if process == "native":
            return self._no_evidence(t, p, "native", process, immediate=True,
                                     why=f"{kind} is the foreground process; Herdr's own detection handles it")
        if process == "absent":
            return self._no_evidence(t, p, reason, process, immediate=True,
                                     why=f"no {kind} process under the pane")

        t.missing_polls = 0
        if not t.owned:
            if t.candidate != kind:
                t.candidate, t.candidate_polls = kind, 0
            t.candidate_polls += 1
            if t.candidate_polls < cfg.claim_after_polls and not vanished:
                return Decision(p.pane_id, "pending", kind, reason, process=process,
                                note=f"candidate {t.candidate_polls}/{cfg.claim_after_polls}")

        try:
            cls = self._classify(t, p, kind)
        except HerdrError as exc:
            note = self._note(t, f"cannot classify {kind}: {exc.code}", logging.WARNING)
            return Decision(p.pane_id, "error", kind, reason, process=process, note=note)

        if cls.skip_update:
            state = t.state if t.owned and t.state else "unknown"
        else:
            state = cls.state
        if t.owned and t.kind == kind and t.state == state:
            return Decision(p.pane_id, "unchanged", kind, reason, state, cls.describe(), process)
        self._report(t, p, kind, state, cls, reason)
        return Decision(p.pane_id, "report", kind, reason, state, cls.describe(), process)

    # ---------------------------------------------------------- evidence
    def _process_evidence(self, t: Track, p: PaneView, kind: str) -> str:
        if not self.cfg.process_check or kind not in SUPPORTED_KINDS:
            return "n/a"
        now = self.clock()
        interval = self.cfg.process_check_interval_ms / 1000.0
        if t.proc_kind == kind and now - t.proc_checked_at < interval:
            return t.proc_result
        result = "n/a"
        try:
            info = self.herdr.process_info(p.pane_id)
        except HerdrError:
            info = None
        if info is not None:
            if any(argv0_matches(argv, (kind,)) for argv in info.foreground):
                result = "native"
            else:
                table = self._ps_table()
                roots = [pid for pid in [info.shell_pid, *info.foreground_pids] if pid]
                if table is not None and roots:
                    found = table.find(roots, names_for(kind, self.cfg.process_names))
                    result = "present" if found else "absent"
        if result == "n/a":
            t.proc_kind = None  # a failed check is retried on the next poll, not cached
        else:
            t.proc_kind, t.proc_result, t.proc_checked_at = kind, result, now
        return result

    def _disambiguate(self, t: Track, p: PaneView, reason: str) -> Tuple[Optional[str], str]:
        """A title or label that matches several kinds: let process evidence
        decide. One candidate running -> that kind; several -> unknown; none
        and every check succeeded -> no agent; a check failed -> unknown."""
        candidates = ambiguous_candidates(p.title, p.label, reason)
        if not self.cfg.process_check or not candidates:
            return UNKNOWN_KIND, reason
        results = {c: self._process_evidence(t, p, c) for c in candidates}
        present = [c for c, r in results.items() if r == "present"]
        if len(present) == 1:
            return present[0], f"{reason}+process"
        if present or any(r == "n/a" for r in results.values()):
            return UNKNOWN_KIND, reason
        return None, reason

    def _no_evidence(self, t: Track, p: PaneView, reason: str, process: str,
                     immediate: bool, why: Optional[str] = None) -> Decision:
        t.candidate, t.candidate_polls = None, 0
        if not t.owned:
            note = why or ""
            if why:
                self._note(t, why, logging.DEBUG)
            return Decision(p.pane_id, "none", None, reason, process=process, note=note)
        t.missing_polls += 1
        why = why or "agent evidence gone (no mapping, title or label match)"
        if immediate or t.missing_polls >= self.cfg.release_after_polls:
            kind = t.kind
            self._release(t, why)
            return Decision(p.pane_id, "release", kind, reason, process=process, note=why)
        return Decision(p.pane_id, "pending", t.kind, reason, t.state, process=process,
                        note=f"evidence missing {t.missing_polls}/{self.cfg.release_after_polls}")

    def _yield(self, t: Track, p: PaneView, why: str) -> Decision:
        # Someone else owns the pane now; dropping ownership without a release
        # leaves their registration intact.
        log.info("%s: %s; stopped reporting", p.pane_id, why)
        t.owned, t.kind, t.state, t.mismatch_polls = False, None, None, 0
        t.candidate, t.candidate_polls = None, 0
        t.note = why
        return Decision(p.pane_id, "skip", p.agent, "", note=why)

    def _classify(self, t: Track, p: PaneView, kind: str) -> Classification:
        if kind == UNKNOWN_KIND:
            return self.classifier.classify(kind, "")
        text = self.herdr.read_detection(p.pane_id)
        digest = hashlib.sha256((kind + "\0" + text).encode("utf-8", "replace")).hexdigest()
        if digest == t.text_hash and t.cached is not None:
            return t.cached
        cls = self.classifier.classify(kind, text)
        t.text_hash, t.cached = digest, cls
        return cls

    # ----------------------------------------------------------- actions
    def _report(self, t: Track, p: PaneView, kind: str, state: str, cls: Classification, reason: str) -> None:
        seq = self.next_seq()
        if not self.dry_run:
            self._guard()
            try:
                self.herdr.report_agent(p.pane_id, SOURCE, kind, state, seq, message=f"screen:{cls.describe()}")
            except HerdrUnavailable:
                # The report may have been applied before the connection
                # failed. Treat the registration as ours with an unknown
                # state: the next poll re-reports the current state (or sees
                # it vanished, or yields to another label). Never leave a
                # registration of ours looking foreign, and never assume the
                # new state reached Herdr.
                t.owned, t.kind, t.state = True, kind, None
                self._persist()
                raise
            except HerdrError as exc:
                self._note(t, f"report failed: {exc.code}", logging.WARNING)
                return
            if self._applied(p.pane_id, kind, state) is False:
                # Herdr answered "ok" but did not apply it (for example a
                # session recorded by a hook, or a lower seq).
                t.owned, t.kind, t.state = False, None, None
                t.candidate, t.candidate_polls = None, 0
                t.paused_until = self.clock() + PAUSE_S
                self._note(t, f"Herdr did not apply our {kind} report; pausing claims here for {int(PAUSE_S)} s",
                           logging.WARNING)
                self._persist()
                return
        first = not t.owned
        t.owned, t.kind, t.state, t.rule = True, kind, state, cls.describe()
        t.mismatch_polls = t.missing_polls = 0
        t.candidate, t.candidate_polls = None, 0
        t.note = None
        t.hint = None
        self._persist()  # at once: a successor reads this (leftovers, hints)
        log.info("%s: %s %s %s (%s, via %s)", p.pane_id, "claimed" if first else "now",
                 kind, state, cls.describe(), reason)

    def _applied(self, pane_id: str, kind: str, state: str) -> Optional[bool]:
        """Read the pane back after a report. None when it cannot be checked."""
        getter = getattr(self.herdr, "get_pane", None)
        if getter is None:
            return None
        try:
            view = getter(pane_id)
        except (HerdrError, HerdrUnavailable):
            return None  # could not verify: assume it applied
        return view.agent == kind and view.agent_status in _COMPATIBLE.get(state, {state})

    def _release(self, t: Track, why: str) -> None:
        if not t.owned:
            return
        kind = t.kind or UNKNOWN_KIND
        if not self.dry_run:
            self._guard()
            try:
                self.herdr.release_agent(t.pane_id, SOURCE, kind, self.next_seq())
            except HerdrUnavailable:
                raise  # stay owned; retried on the next poll or at shutdown
            except HerdrError as exc:
                log.info("%s: release of %s returned %s", t.pane_id, kind, exc.code)
        log.info("%s: released %s (%s)", t.pane_id, kind, why)
        t.owned, t.kind, t.state, t.rule = False, None, None, None
        t.missing_polls = t.mismatch_polls = 0
        t.text_hash, t.cached = None, None
        t.note = None
        self._persist()

    def shutdown(self, timeout: float = 5.0, fast: bool = False) -> int:
        """Release every registration this source owns. Returns how many.

        ``fast`` sends all releases over the socket API at once (no child
        processes) and waits at most ``timeout`` for replies. Nothing is
        released when ``can_mutate`` says the server went away."""
        owned = [t for t in self.tracks.values() if t.owned]
        if owned and not self.can_mutate():
            log.info("shutdown: server gone; leaving %d registration(s) to it and the next reporter", len(owned))
            return 0
        if fast and owned and not self.dry_run and hasattr(self.herdr, "release_many_api"):
            items = [{"pane_id": t.pane_id, "source": SOURCE, "agent": t.kind or UNKNOWN_KIND,
                      "seq": self.next_seq()} for t in owned]
            sent, confirmed = self.herdr.release_many_api(items, timeout)
            sent_ids = set(sent)
            for t in owned:
                if t.pane_id in sent_ids:
                    log.info("%s: released %s (reporter stopping)", t.pane_id, t.kind)
                    t.owned, t.kind, t.state = False, None, None
                else:  # stays in the owned file for the next reporter to resume or sweep
                    log.warning("%s: release of %s could not be sent", t.pane_id, t.kind)
            if confirmed < len(sent):
                log.info("shutdown: %d of %d release(s) sent but not yet confirmed",
                         len(sent) - confirmed, len(sent))
            self._persist()
            return len(sent)
        deadline = self.clock() + timeout
        released = 0
        for t in owned:
            if self.clock() > deadline:
                log.warning("shutdown: out of time; %s left registered", t.pane_id)
                continue
            try:
                self._release(t, "reporter stopping")
                released += 1
            except HerdrUnavailable:
                log.info("shutdown: server unreachable; %s registration ends with the server", t.pane_id)
                t.owned = False
        self._persist()
        return released

    def _persist(self) -> None:
        current = self.owned()
        if current != self._last_owned:
            self._last_owned = current
            if self.on_owned_change and not self.dry_run:
                self.on_owned_change(current)
