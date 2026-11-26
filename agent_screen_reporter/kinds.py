"""Agent-kind evidence: explicit mappings, terminal titles, pane labels, processes.

The title and label patterns are deliberately conservative. They only match
title formats that the agent itself writes and that no other supported agent
shares. A spinner glyph alone, for example, is used by several agents and is
not treated as evidence of any one of them.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import SUPPORTED_KINDS, UNKNOWN_KIND

# Title formats written by the agents themselves (raw OSC title, not stripped).
TITLE_PATTERNS: Dict[str, Tuple[str, ...]] = {
    # OpenCode: "OC | <session title>", plain "opencode" before a session exists.
    "opencode": (r"^OC \| \S", r"^opencode$"),
    # Claude Code: "✳ <summary>" when idle, half-circle spinner while busy
    # (2.1.228+). Braille spinners are shared with other agents and excluded.
    "claude": (r"^✳ \S", r"^[◐-◓] \S", r"^Claude Code$"),
    # Codex has no distinctive title format; only an explicit name counts.
    "codex": (r"^codex$", r"^codex [-|–—·] "),
    # Grok Build: "grok" or "<session> - grok", optionally after a spinner.
    "grok": (r"(?:^|^[⠁-⣿] |\s-\s)grok$",),
    # Antigravity CLI.
    "agy": (r"^agy$", r"^antigravity$", r"^(?:agy|antigravity) [-|–—·] "),
}

_COMPILED = {kind: tuple(re.compile(p) for p in pats) for kind, pats in TITLE_PATTERNS.items()}

# A label counts when it *is* a kind name, or starts with one followed by a
# space, colon, '#', '|' or '›'. "claude-notes" or "codexplorer" do not count.
_LABEL_NAME = re.compile(
    r"^(opencode|claude|codex|grok|agy|antigravity)(?:$|[\s:#|›])", re.IGNORECASE
)
# Labelling plugins often prefix "<process> › " to the title; strip it so the
# title patterns can apply to the remainder ("atuin › OC | my session").
_LABEL_PREFIX = re.compile(r"^[A-Za-z0-9._-]{1,32} › ")


def title_candidates(title: Optional[str]) -> List[str]:
    """Every kind whose title pattern matches (usually zero or one)."""
    if not title:
        return []
    title = title.strip()
    return [kind for kind, pats in _COMPILED.items() if any(p.search(title) for p in pats)]


def match_title(title: Optional[str]) -> Optional[str]:
    """Return a kind, UNKNOWN_KIND when several kinds match, or None."""
    hits = title_candidates(title)
    if not hits:
        return None
    if len(hits) > 1:
        return UNKNOWN_KIND
    return hits[0]


def _strip_label_prefixes(label: str) -> str:
    stripped = label
    while _LABEL_PREFIX.match(stripped):
        stripped = _LABEL_PREFIX.sub("", stripped, count=1)
    return stripped


def _label_name(text: str) -> Optional[str]:
    m = _LABEL_NAME.match(text)
    if not m:
        return None
    name = m.group(1).lower()
    return "agy" if name == "antigravity" else name


def label_candidates(label: Optional[str]) -> List[str]:
    """Kinds the label points at. The inner title (after "<process> › "
    prefixes) wins, so "claude › OC | session" means opencode; a label that
    starts with a kind name ("claude › my repo") is the fallback."""
    if not label:
        return []
    label = label.strip()
    stripped = _strip_label_prefixes(label)
    hits = title_candidates(stripped)
    if hits:
        return hits
    name = _label_name(stripped) or _label_name(label)
    return [name] if name else []


def match_label(label: Optional[str]) -> Optional[str]:
    hits = label_candidates(label)
    if not hits:
        return None
    if len(hits) > 1:
        return UNKNOWN_KIND
    return hits[0]


def ambiguous_candidates(title: Optional[str], label: Optional[str], reason: str) -> List[str]:
    """For a kind resolved as UNKNOWN from a title or label: the candidates."""
    if reason == "title":
        return title_candidates(title)
    if reason == "label":
        return label_candidates(label)
    return []


def resolve_kind(
    pane_id: str,
    title: Optional[str],
    label: Optional[str],
    pane_kinds: Dict[str, str],
    title_matching: bool = True,
    label_matching: bool = True,
) -> Tuple[Optional[str], str]:
    """Pick the kind for a pane: explicit mapping, then title, then label.

    Returns (kind, reason). kind is None when there is no evidence of an agent,
    and UNKNOWN_KIND when there is evidence but no single reliable kind.
    """
    if pane_id in pane_kinds:
        return pane_kinds[pane_id], "mapping"
    if title_matching:
        kind = match_title(title)
        if kind:
            return kind, "title"
    if label_matching:
        kind = match_label(label)
        if kind:
            return kind, "label"
    return None, "none"


# ---------------------------------------------------------------- processes

_INTERPRETERS = {"node", "nodejs", "bun", "deno", "sh", "bash", "zsh", "dash"}
_SCRIPT_EXTS = (".js", ".mjs", ".cjs", ".ts", ".py", ".sh")


def _base(path: str) -> str:
    name = os.path.basename(path.rstrip("/"))
    return name[1:] if name.startswith("-") else name  # login shells: "-zsh"


def _strip_ext(name: str) -> str:
    for ext in _SCRIPT_EXTS:
        if name.endswith(ext):
            return name[: -len(ext)]
    return name


def argv0_matches(argv: Sequence[str], names: Iterable[str]) -> bool:
    """True when the executable itself is named after the agent."""
    return bool(argv) and _base(argv[0]) in set(names)


def process_matches(argv: Sequence[str], names: Iterable[str]) -> bool:
    """True when a process looks like the agent: by executable name, or as a
    script run by an interpreter (``node .../codex.js``, ``python3 .../grok``)."""
    names = set(names)
    if not argv:
        return False
    if _base(argv[0]) in names:
        return True
    # macOS framework Python runs as ".../Python.app/Contents/MacOS/Python".
    interp = _base(argv[0]).lower()
    if interp in _INTERPRETERS or interp.startswith("python"):
        # The script is the first non-option argument ("node --no-warnings
        # --max-old-space-size=4096 .../codex.js", "python3 -u -O .../grok").
        for arg in argv[1:8]:
            if arg.startswith("-"):
                continue
            if _strip_ext(_base(arg)) in names:
                return True
            segments = arg.split("/")
            if any(seg in names for seg in segments[:-1]):
                return True
            break
    return False


def names_for(kind: str, process_names: Dict[str, Tuple[str, ...]]) -> Tuple[str, ...]:
    if kind not in SUPPORTED_KINDS:
        return ()
    return tuple(process_names.get(kind, ()))


def describe_patterns() -> List[str]:
    return [f"{kind}: {' | '.join(p)}" for kind, p in TITLE_PATTERNS.items()]
