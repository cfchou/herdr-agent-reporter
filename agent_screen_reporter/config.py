"""Plugin configuration: ``config.toml`` in Herdr's per-plugin config dir."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import PLUGIN_ID, SUPPORTED_KINDS, UNKNOWN_KIND
from . import tomlmini
from .callsign import DEFAULT_CODES, KIND_RE, parse_codes

DEFAULT_PROCESS_NAMES: Dict[str, Tuple[str, ...]] = {
    "opencode": ("opencode",),
    "claude": ("claude", "claude-code"),
    "codex": ("codex",),
    "grok": ("grok",),
    "agy": ("agy", "antigravity"),
}

@dataclass
class Config:
    poll_interval_ms: int = 1000
    # Explicit pane-id -> kind mappings; highest priority.
    pane_kinds: Dict[str, str] = field(default_factory=dict)
    title_matching: bool = True
    label_matching: bool = True
    # Require the agent's process under the pane's process tree (when the
    # tree can be inspected) before claiming a pane, and release when it exits.
    process_check: bool = True
    process_check_interval_ms: int = 3000
    process_names: Dict[str, Tuple[str, ...]] = field(
        default_factory=lambda: dict(DEFAULT_PROCESS_NAMES)
    )
    # Register panes whose kind is "unknown" (explicit mapping or an
    # ambiguous title) as agent "unknown" with state "unknown".
    report_unknown: bool = True
    # Polls a new candidate must be seen before the first report. This gives
    # Herdr's own detection the first chance to claim the pane.
    claim_after_polls: int = 2
    # Polls without evidence before an owned registration is released.
    release_after_polls: int = 2
    # How long the reporter waits for the Herdr API at start (seconds).
    startup_timeout_s: int = 30
    # Name every unnamed live agent <code><n> (oc1, cc2, ...) as soon as
    # Herdr reports it; kind -> code.
    callsigns: bool = True
    callsign_codes: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CODES))
    log_level: str = "info"
    path: Optional[str] = None
    warnings: List[str] = field(default_factory=list)


def default_config_dir(env: Optional[Dict[str, str]] = None) -> str:
    env = os.environ if env is None else env
    if env.get("HERDR_PLUGIN_CONFIG_DIR"):
        return env["HERDR_PLUGIN_CONFIG_DIR"]
    base = env.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "herdr", "plugins", "config", PLUGIN_ID)


def default_config_path(env: Optional[Dict[str, str]] = None) -> str:
    env = os.environ if env is None else env
    if env.get("ASR_CONFIG"):
        return env["ASR_CONFIG"]
    return os.path.join(default_config_dir(env), "config.toml")


def parse_toml(text: str) -> Dict[str, Any]:
    try:
        import tomllib  # type: ignore[import-not-found]  # Python 3.11+
    except ImportError:
        return tomlmini.loads(text)
    return tomllib.loads(text)


def _as_bool(raw: Dict[str, Any], key: str, default: bool, warnings: List[str]) -> bool:
    if key not in raw:
        return default
    value = raw[key]
    if isinstance(value, bool):
        return value
    warnings.append(f"{key}: expected true/false, using {default}")
    return default


def _as_int(raw: Dict[str, Any], key: str, default: int, lo: int, hi: int, warnings: List[str]) -> int:
    if key not in raw:
        return default
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int):
        warnings.append(f"{key}: expected an integer, using {default}")
        return default
    if not lo <= value <= hi:
        clamped = min(max(value, lo), hi)
        warnings.append(f"{key}: {value} out of range {lo}..{hi}, using {clamped}")
        return clamped
    return value


def normalize_kind(value: Any, warnings: List[str], where: str) -> str:
    if isinstance(value, str):
        kind = value.strip().lower()
        if kind in ("antigravity", "antigravity-cli"):
            kind = "agy"
        if kind in SUPPORTED_KINDS or kind == UNKNOWN_KIND:
            return kind
    warnings.append(
        f"{where}: {value!r} is not one of {', '.join(SUPPORTED_KINDS)} or {UNKNOWN_KIND}; using {UNKNOWN_KIND}"
    )
    return UNKNOWN_KIND


_KNOWN_KEYS = {
    "poll_interval_ms", "pane_kinds", "title_matching", "label_matching",
    "process_check", "process_check_interval_ms", "process_names",
    "report_unknown", "claim_after_polls", "release_after_polls",
    "startup_timeout_s", "log_level", "callsigns", "callsign_codes",
}


def from_mapping(raw: Dict[str, Any], path: Optional[str] = None) -> Config:
    cfg = Config(path=path)
    w = cfg.warnings
    for key in sorted(set(raw) - _KNOWN_KEYS):
        w.append(f"unknown key {key!r} ignored")
    cfg.poll_interval_ms = _as_int(raw, "poll_interval_ms", cfg.poll_interval_ms, 250, 60000, w)
    cfg.process_check_interval_ms = _as_int(
        raw, "process_check_interval_ms", cfg.process_check_interval_ms, 250, 600000, w
    )
    cfg.claim_after_polls = _as_int(raw, "claim_after_polls", cfg.claim_after_polls, 1, 100, w)
    cfg.release_after_polls = _as_int(raw, "release_after_polls", cfg.release_after_polls, 1, 100, w)
    cfg.startup_timeout_s = _as_int(raw, "startup_timeout_s", cfg.startup_timeout_s, 1, 600, w)
    cfg.title_matching = _as_bool(raw, "title_matching", cfg.title_matching, w)
    cfg.label_matching = _as_bool(raw, "label_matching", cfg.label_matching, w)
    cfg.process_check = _as_bool(raw, "process_check", cfg.process_check, w)
    cfg.report_unknown = _as_bool(raw, "report_unknown", cfg.report_unknown, w)
    cfg.callsigns = _as_bool(raw, "callsigns", cfg.callsigns, w)
    cfg.callsign_codes = parse_codes(raw.get("callsign_codes"), w)

    level = raw.get("log_level", cfg.log_level)
    if level not in ("debug", "info", "warning", "error"):
        w.append(f"log_level: {level!r} invalid, using 'info'")
        level = "info"
    cfg.log_level = level

    kinds = raw.get("pane_kinds", {})
    if not isinstance(kinds, dict):
        w.append("pane_kinds: expected a table of \"pane-id\" = \"kind\"")
        kinds = {}
    for pane_id, kind in kinds.items():
        cfg.pane_kinds[str(pane_id)] = normalize_kind(kind, w, f"pane_kinds.{pane_id}")

    names = raw.get("process_names", {})
    if not isinstance(names, dict):
        w.append("process_names: expected a table of kind = [names]")
        names = {}
    for kind, value in names.items():
        # Any Herdr kind: reports use the supported kinds' entries, the
        # callsign phantom check uses every kind's.
        kind = str(kind).strip().lower()
        if kind in ("antigravity", "antigravity-cli"):
            kind = "agy"
        if not KIND_RE.fullmatch(kind):
            w.append(f"process_names.{kind}: invalid kind ignored")
            continue
        if not (isinstance(value, list) and value and all(isinstance(v, str) and v for v in value)):
            w.append(f"process_names.{kind}: expected a non-empty list of names, keeping defaults")
            continue
        cfg.process_names[kind] = tuple(value)
    return cfg


def load(path: Optional[str] = None) -> Config:
    path = path or default_config_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return Config(path=None)
    except OSError as exc:
        cfg = Config(path=path)
        cfg.warnings.append(f"cannot read {path}: {exc}; using defaults")
        return cfg
    try:
        raw = parse_toml(text)
    except ValueError as exc:  # tomllib.TOMLDecodeError and TomlError are ValueErrors
        cfg = Config(path=path)
        cfg.warnings.append(f"cannot parse {path}: {exc}; using defaults")
        return cfg
    return from_mapping(raw, path)
