"""Classify a detection screen with Herdr's installed manifests.

The screen text is written to a private temporary file (mode 0600, removed
right after) and passed to ``herdr agent explain --file PATH --agent KIND``.
No lifecycle rules live in this package: whatever manifest Herdr has
installed (remote or local override) decides the state.

Only the state, the matched rule id and a few flags are kept. The explain JSON
also contains ``region_preview`` screen excerpts; those are never stored or
logged.

Limitation: file mode only evaluates screen-text regions. Rules on the OSC
title or OSC progress regions never match here.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from . import REPORTABLE_STATES, UNKNOWN_KIND


@dataclass(frozen=True)
class Classification:
    state: str                 # idle | working | blocked | unknown
    rule: Optional[str]        # matched rule id, or None
    fallback: Optional[str]    # explain's fallback_reason, if any
    skip_update: bool = False  # manifest says: keep the previous state

    def describe(self) -> str:
        if self.rule:
            return self.rule
        return self.fallback or "no-rule"


def from_explain(data: Dict[str, Any]) -> Classification:
    state = data.get("state")
    if state == "done":
        state = "idle"
    if state not in REPORTABLE_STATES:
        state = "unknown"
    rule = data.get("matched_rule") or {}
    fallback = data.get("fallback_reason")
    if fallback == "unknown_agent":
        state = "unknown"
    return Classification(
        state=state,
        rule=rule.get("id") if isinstance(rule, dict) else None,
        fallback=fallback,
        skip_update=bool(data.get("skip_state_update")),
    )


ExplainFn = Callable[[str, str], Dict[str, Any]]


def remove_stale_screens(tmp_dir: str, prefix: str) -> int:
    """Delete screen files a killed reporter left behind (its ``finally``
    never ran). Only this server's prefix, so a reporter for another server
    sharing the directory is not disturbed."""
    removed = 0
    try:
        names = os.listdir(tmp_dir)
    except OSError:
        return 0
    for name in names:
        if name.startswith(prefix) and name.endswith(".txt"):
            try:
                os.unlink(os.path.join(tmp_dir, name))
                removed += 1
            except OSError:
                pass
    return removed


class Classifier:
    def __init__(self, explain_file: ExplainFn, tmp_dir: Optional[str] = None,
                 prefix: str = "screen-") -> None:
        self._explain_file = explain_file
        self._tmp_dir = tmp_dir
        self._prefix = prefix

    def classify(self, kind: str, text: str) -> Classification:
        if kind == UNKNOWN_KIND:
            return Classification(state="unknown", rule=None, fallback="unknown_kind")
        if self._tmp_dir:
            os.makedirs(self._tmp_dir, mode=0o700, exist_ok=True)
        fd, path = tempfile.mkstemp(prefix=self._prefix, suffix=".txt", dir=self._tmp_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", errors="replace") as fh:
                fh.write(text)
            return from_explain(self._explain_file(path, kind))
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
