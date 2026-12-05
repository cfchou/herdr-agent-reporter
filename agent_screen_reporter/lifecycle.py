"""Run / stop the headless reporter, with one reporter per Herdr server.

The [[startup]] command (and the "start" action) *is* the reporter: a child
process of the Herdr server, with no pane or tab. Herdr 0.9.5 never stops such
a command by itself (not on server stop, live handoff or plugin unlink; it is
orphaned instead), so the reporter supervises itself:

* One reporter per server: an exclusive flock(2) per server socket. A new
  reporter that finds a healthy one exits at once. If the holder belongs to a
  previous server (live handoff: the new server runs startup while the old
  one still lives), the new one waits for it to exit, then sends SIGUSR1
  ("exit quietly": no releases, owned file untouched), then SIGKILL, and
  takes over. SIGTERM is reserved for ``stop`` (release, then exit).
* A watchdog thread exits the process within about a second when its parent
  (the Herdr server that started it) changes. It does not release anything:
  the successor uses the same source id, and Herdr already dropped the
  registrations (handoff) or is gone (server stop).
* ``stop`` signals the recorded pid after checking that it is a live
  agent_screen_reporter process with the recorded start time.
* A second thread names new agents with callsigns (see ``callsign``).
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import logging
import logging.handlers
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from . import PLUGIN_ID, SOURCE, __version__
from .callsign import CallsignWatch, Namer, agent_process_check, describe, plan
from .classify import Classifier, remove_stale_screens
from .config import Config
from .engine import Engine, StopRequested
from .herdr import Herdr, HerdrError, HerdrUnavailable
from . import procs

log = logging.getLogger("asr")

TAKEOVER_WAIT_S = 15.0       # how long a new reporter waits for an orphaned one
MAX_DOWN_S = 120.0           # exit if the API stays unreachable this long
CALLSIGN_JOIN_S = 1.5        # wait this long for the callsign thread at exit


# ------------------------------------------------------------------ paths
@dataclass
class Paths:
    state_dir: str
    key: str

    @classmethod
    def for_server(cls, socket_path: str, env: Optional[Dict[str, str]] = None) -> "Paths":
        env = os.environ if env is None else env
        state_dir = env.get("HERDR_PLUGIN_STATE_DIR")
        if not state_dir:
            base = env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
            state_dir = os.path.join(base, "herdr", "plugins", PLUGIN_ID)
        real = os.path.realpath(socket_path)
        key = hashlib.sha1(real.encode("utf-8")).hexdigest()[:12]
        return cls(state_dir, key)

    def _p(self, name: str) -> str:
        return os.path.join(self.state_dir, name)

    @property
    def reporter_lock(self) -> str:
        return self._p(f"reporter-{self.key}.lock")

    @property
    def reporter_json(self) -> str:
        return self._p(f"reporter-{self.key}.json")

    @property
    def owned_json(self) -> str:
        return self._p(f"owned-{self.key}.json")

    @property
    def seq_json(self) -> str:
        return self._p(f"seq-{self.key}.json")

    @property
    def callsigns_json(self) -> str:
        return self._p(f"callsigns-{self.key}.json")

    @property
    def screen_prefix(self) -> str:
        return f"screen-{self.key}-"

    @property
    def log_file(self) -> str:
        return self._p(f"reporter-{self.key}.log")

    @property
    def tmp_dir(self) -> str:
        return self._p("tmp")

    def ensure(self) -> None:
        os.makedirs(self.state_dir, mode=0o700, exist_ok=True)


# ------------------------------------------------------------------ locks
class FileLock:
    """An flock(2) lock. The kernel drops it when the holder dies."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.fd: Optional[int] = None

    def acquire(self) -> bool:
        if self.fd is not None:
            return True
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                return False
            raise
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def lock_is_held(path: str) -> bool:
    """True while a live process holds the lock. Never creates the file (or
    fails) when the state directory does not exist yet."""
    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
            return True
        raise
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


# ------------------------------------------------------------------ files
def read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: str, data: Dict[str, Any]) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1, sort_keys=True)
    os.replace(tmp, path)


def remove(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def load_seq(paths: Paths) -> int:
    return _int(read_json(paths.seq_json).get("last_seq")) or 0


def save_seq(paths: Paths, seq: int) -> None:
    try:
        write_json(paths.seq_json, {"last_seq": seq})
    except OSError:
        pass


def load_callsign_numbers(paths: Paths) -> Dict[str, int]:
    raw = read_json(paths.callsigns_json).get("last_numbers")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0}


def save_callsign_numbers(paths: Paths, numbers: Dict[str, int]) -> None:
    try:
        write_json(paths.callsigns_json, {"last_numbers": dict(numbers)})
    except OSError as exc:
        log.warning("callsigns: could not save last numbers to %s: %s", paths.callsigns_json, exc)


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# -------------------------------------------------------------- processes
class ProcInspector:
    """Facts about other processes, via kill(0) and ps."""

    def alive(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _ps(self, pid: int, field: str) -> Optional[str]:
        try:
            # Fixed locale (lstart text must match between the reporter and
            # `stop` run from any shell) and no truncation of args.
            res = subprocess.run(["ps", "-ww", "-o", f"{field}=", "-p", str(pid)], env=procs.ps_env(),
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        out = res.stdout.decode("utf-8", "replace").strip()
        return out if res.returncode == 0 and out else None

    def ppid(self, pid: int) -> Optional[int]:
        return _int(self._ps(pid, "ppid"))

    def start_time(self, pid: int) -> Optional[str]:
        return self._ps(pid, "lstart")

    def args(self, pid: int) -> str:
        return self._ps(pid, "args") or ""


def is_reporter(info: Dict[str, Any], inspector: ProcInspector) -> bool:
    """The recorded pid is a live reporter process, and the same one that
    wrote the record (start time matches), not a process that reused its pid."""
    pid = _int(info.get("pid"))
    if not pid or pid == os.getpid() or not inspector.alive(pid):
        return False
    if "agent_screen_reporter" not in inspector.args(pid):
        return False
    recorded = info.get("start_time")
    return not recorded or inspector.start_time(pid) == recorded


def is_orphaned(info: Dict[str, Any], inspector: ProcInspector) -> bool:
    """The reporter's parent is no longer the process that started it."""
    pid, parent = _int(info.get("pid")), _int(info.get("parent_pid"))
    if not pid or not parent:
        return False
    current = inspector.ppid(pid)
    return current is not None and (current != parent or not inspector.alive(parent))


def is_healthy(info: Dict[str, Any], inspector: ProcInspector, my_server: Optional[int]) -> bool:
    """A reporter that keeps running: not orphaned, and (when this process was
    started by Herdr, so ``my_server`` is the current server's pid) a child of
    the same server. During a live handoff the new server runs startup while
    the old server still lives; the old reporter is then not healthy even
    though it is not orphaned yet."""
    if is_orphaned(info, inspector):
        return False
    return my_server is None or _int(info.get("parent_pid")) == my_server


def acquire_reporter_lock(paths: Paths, out: Callable[[str], None], inspector: ProcInspector,
                          sleep: Callable[[float], None] = time.sleep,
                          clock: Callable[[], float] = time.monotonic,
                          kill: Callable[[int, int], None] = os.kill,
                          wait_s: float = TAKEOVER_WAIT_S,
                          my_server: Optional[int] = None) -> Optional[FileLock]:
    """Return the server lock, or None when a healthy reporter already runs."""
    lock = FileLock(paths.reporter_lock)
    if lock.acquire():
        return lock
    deadline = clock() + wait_s
    announced = False
    while True:
        info = read_json(paths.reporter_json)
        if is_reporter(info, inspector):
            if is_healthy(info, inspector, my_server):
                out(f"agent-screen-reporter: already running (pid {info['pid']}); exiting")
                return None
            if not announced:
                out(f"agent-screen-reporter: reporter pid {info['pid']} belongs to a previous server; "
                    "waiting for it to exit")
                announced = True
        if lock.acquire():
            return lock
        if clock() >= deadline:
            break
        sleep(0.2)
    info = read_json(paths.reporter_json)
    if is_reporter(info, inspector) and not is_healthy(info, inspector, my_server):
        pid = int(info["pid"])
        for sig, grace in ((signal.SIGUSR1, 3.0), (signal.SIGKILL, 2.0)):
            try:
                kill(pid, sig)
            except OSError:
                pass
            end = clock() + grace
            while clock() < end:
                if lock.acquire():
                    out(f"agent-screen-reporter: ended previous server's reporter pid {pid}; taking over")
                    return lock
                sleep(0.2)
    out("agent-screen-reporter: the server lock is held by another reporter; exiting")
    return None


class ParentWatch(threading.Thread):
    """Exit when the parent process changes (server stopped or handed off)."""

    def __init__(self, on_orphan: Callable[[], None], parent: Optional[int] = None, interval: float = 1.0,
                 getppid: Callable[[], int] = os.getppid,
                 hard_exit: Callable[[int], None] = os._exit, grace: float = 3.0) -> None:
        super().__init__(name="asr-parent-watch", daemon=True)
        # The parent recorded at process start, not when the watch starts:
        # the server may already be gone after the API and lock waits.
        self.parent = getppid() if parent is None else parent
        self._getppid = getppid
        self._on_orphan = on_orphan
        self._interval = interval
        self._hard_exit = hard_exit
        self._grace = grace

    def orphaned(self) -> bool:
        return self._getppid() != self.parent

    def run(self) -> None:
        while not self.orphaned():
            time.sleep(self._interval)
        log.info("parent process %d is gone (server stopped or handed off); exiting without releasing",
                 self.parent)
        self._on_orphan()
        time.sleep(self._grace)  # let the main thread finish; then make sure
        self._hard_exit(0)


# ---------------------------------------------------------------- logging
class _SafeStream(logging.StreamHandler):
    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:  # noqa: BLE001 - logging must never break the reporter
            pass

    def handleError(self, record: logging.LogRecord) -> None:  # pragma: no cover
        pass


def setup_logging(level: str, log_file: Optional[str] = None, stream: bool = True) -> None:
    root = logging.getLogger("asr")
    root.handlers[:] = []
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    root.propagate = False
    if stream:
        h = _SafeStream(sys.stderr)
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
        root.addHandler(h)
    if log_file:
        try:
            fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=512 * 1024, backupCount=1)
            fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            root.addHandler(fh)
        except OSError:
            pass


def _detach_output() -> None:
    """Herdr captures a plugin command's stdout/stderr in a pipe that breaks
    when the server goes away; a long-running reporter writes to its log file
    only."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()  # the "running headless" line must reach Herdr's log first
        except (OSError, ValueError):
            pass
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
    finally:
        os.close(devnull)


# -------------------------------------------------------------------- run
def wait_for_api(herdr: Any, timeout: float, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic,
                 abort: Callable[[], bool] = lambda: False) -> bool:
    deadline = clock() + timeout
    while True:
        if abort():
            return False
        try:
            herdr.ping()
            return True
        except (HerdrUnavailable, HerdrError):
            if clock() >= deadline:
                return False
            sleep(0.5)


class StopFlag:
    def __init__(self) -> None:
        self.reason: Optional[str] = None
        self.at: Optional[float] = None

    def set(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason
            self.at = time.monotonic()

    def release_budget(self) -> float:
        """Seconds for releasing registrations. SIGHUP (a terminal closing a
        foreground run) allows little time; SIGTERM from `stop` has time."""
        if self.reason != "SIGHUP" or self.at is None:
            return 2.0
        return max(0.05, 0.4 - (time.monotonic() - self.at))

    @property
    def quiet(self) -> bool:
        """SIGUSR1: a reporter for the current server is taking over; exit
        without touching registrations or the owned file."""
        return self.reason == "SIGUSR1"

    def __bool__(self) -> bool:
        return self.reason is not None


def install_signal_handlers(stop: StopFlag) -> None:
    def handler(signum: int, _frame: Any) -> None:
        stop.set(signal.Signals(signum).name)

    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
        signal.signal(sig, handler)


def run_loop(engine: Engine, cfg: Config, stop: StopFlag,
             sleep: Callable[[float], None] = time.sleep,
             max_polls: Optional[int] = None,
             clock: Callable[[], float] = time.monotonic,
             max_down_s: float = MAX_DOWN_S) -> str:
    """Poll until stopped. Returns the stop reason."""
    backoff = 0.0
    polls = 0
    down_since: Optional[float] = None
    while not stop:
        try:
            engine.poll()
        except StopRequested:
            break
        except HerdrUnavailable as exc:
            if down_since is None:
                down_since = clock()
                log.warning("Herdr API unreachable (%s); retrying", exc)
            elif clock() - down_since >= max_down_s:
                stop.set("server unreachable")
                break
            backoff = min(max(1.0, backoff * 2), 10.0)
        except Exception:  # noqa: BLE001 - keep reporting across bugs; never log screens
            log.exception("poll failed")
            backoff = min(max(1.0, backoff * 2), 10.0)
        else:
            if down_since is not None:
                log.info("Herdr API reachable again")
                down_since = None
            backoff = 0.0
        polls += 1
        if max_polls is not None and polls >= max_polls:
            stop.set("max polls")
            break
        _sleep_interruptibly(backoff or cfg.poll_interval_ms / 1000.0, stop, sleep)
    return stop.reason or "stopped"


def _sleep_interruptibly(seconds: float, stop: StopFlag, sleep: Callable[[float], None]) -> None:
    # Short steps so a signal (which only sets the flag) stops us within 0.1 s.
    left = seconds
    while left > 0 and not stop:
        step = min(0.1, left)
        sleep(step)
        left -= step


def presence_check(cfg: Config, herdr: Any) -> Any:
    """Phantom check for callsigns; off with ``process_check = false``."""
    return agent_process_check(herdr, cfg.process_names, procs.snapshot) if cfg.process_check else None


def start_callsigns(cfg: Config, herdr: Any, stop: Callable[[], bool],
                    can_mutate: Callable[[], bool], paths: Optional[Paths] = None) -> Optional[CallsignWatch]:
    """Start the callsign watcher thread, unless callsigns are off."""
    if not (cfg.callsigns and cfg.callsign_codes):
        return None
    namer = Namer(herdr, cfg.callsign_codes, can_mutate=can_mutate, present=presence_check(cfg, herdr),
                  last_numbers=load_callsign_numbers(paths) if paths is not None else None,
                  on_numbers=(lambda nums: save_callsign_numbers(paths, nums)) if paths is not None else None)
    watcher = CallsignWatch(namer, herdr, stop=stop)
    watcher.start()
    return watcher


def run(cfg: Config, herdr: Herdr, paths: Paths, out: Callable[[str], None] = print,
        inspector: Optional[ProcInspector] = None, env: Optional[Dict[str, str]] = None) -> int:
    inspector = inspector or ProcInspector()
    env = os.environ if env is None else env
    parent = os.getppid()
    if parent == 1:
        out("agent-screen-reporter: no parent process to follow; start it with the plugin's start action")
        return 2
    # [[startup]] and actions run as children of the server, with the plugin's
    # environment; then the parent is the current server.
    launched_by_herdr = env.get("HERDR_PLUGIN_ID") == PLUGIN_ID
    parent_changed = lambda: os.getppid() != parent  # noqa: E731
    if not wait_for_api(herdr, cfg.startup_timeout_s, abort=parent_changed):
        out("agent-screen-reporter: server gone while starting" if parent_changed()
            else f"agent-screen-reporter: Herdr API not reachable at {herdr.socket_path}")
        return 1
    paths.ensure()
    lock = acquire_reporter_lock(paths, out, inspector, my_server=parent if launched_by_herdr else None)
    if lock is None:
        return 0
    if parent_changed():
        # Orphaned while waiting for the lock: the next server starts its own.
        lock.release()
        out("agent-screen-reporter: server gone while starting")
        return 1
    removed = remove_stale_screens(paths.tmp_dir, paths.screen_prefix)
    stop = StopFlag()
    install_signal_handlers(stop)
    info = {"pid": os.getpid(), "parent_pid": parent, "start_time": inspector.start_time(os.getpid()),
            "version": __version__, "socket": herdr.socket_path, "started_unix_ms": int(time.time() * 1000)}
    write_json(paths.reporter_json, info)
    out(f"agent-screen-reporter: running headless (pid {os.getpid()}); log: {paths.log_file}")
    interactive = sys.stdout.isatty()
    if not interactive:
        _detach_output()
    setup_logging(cfg.log_level, paths.log_file, stream=interactive)

    watch = ParentWatch(on_orphan=lambda: stop.set("server gone"), parent=parent)
    watch.start()

    def save_owned(owned: Dict[str, Dict[str, Any]]) -> None:
        try:
            write_json(paths.owned_json, owned)
        except OSError as exc:
            log.warning("cannot save ownership state: %s", exc)

    classifier = Classifier(lambda path, kind: herdr.explain_file(path, kind, timeout=10),
                            paths.tmp_dir, prefix=paths.screen_prefix)
    engine = Engine(
        herdr=herdr,
        classifier=classifier,
        cfg=cfg,
        process_snapshot=procs.snapshot,
        persisted=read_json(paths.owned_json),
        on_owned_change=save_owned,
        should_stop=lambda: bool(stop),
        can_mutate=lambda: not watch.orphaned() and not stop.quiet,
        sweep_leftovers=True,
        seq_floor=load_seq(paths),
        on_seq=lambda seq: save_seq(paths, seq),
    )
    if removed:
        log.info("removed %d screen file(s) left by a killed reporter", removed)
    for w in cfg.warnings:
        log.warning("config: %s", w)
    log.info("Agent Screen Reporter %s (pid %d, parent %d) watching %s as source %s (config: %s; %d mapping(s))",
             __version__, os.getpid(), parent, herdr.socket_path, SOURCE, cfg.path or "defaults",
             len(cfg.pane_kinds))
    # Renames stop with the reporter, on takeover (SIGUSR1) and when orphaned.
    callsigns = start_callsigns(cfg, herdr, stop=lambda: bool(stop) or watch.orphaned(),
                                can_mutate=lambda: not stop and not watch.orphaned(), paths=paths)
    if callsigns:
        log.info("callsigns on: %s", describe(cfg.callsign_codes))
    reason = "error"
    try:
        reason = run_loop(engine, cfg, stop)
    finally:
        if watch.orphaned() or stop.quiet:
            log.info("stopping (%s); registrations left to Herdr and the next reporter",
                     "taken over" if stop.quiet else (stop.reason or "server gone"))
        else:
            # Releases first: after SIGHUP Herdr allows only about 0.4 s.
            released = engine.shutdown(timeout=stop.release_budget(), fast=True)
            log.info("stopping (%s); released %d registration(s)", stop.reason or reason, released)
        if callsigns is not None:
            # Let an in-flight rename finish before a successor can start (the
            # stop flag already blocks new ones; the thread sees it within one
            # stream read, about 1 s).
            callsigns.join(CALLSIGN_JOIN_S)
        if read_json(paths.reporter_json).get("pid") == os.getpid():
            remove(paths.reporter_json)
        lock.release()
    return 0


# ------------------------------------------------------------- stop/status
def release_leftovers(herdr: Any, paths: Paths, out: Callable[[str], None]) -> int:
    """Release what a killed or crashed reporter left registered (its owned
    file). Entries that cannot be sent (no server) stay in the file."""
    owned = read_json(paths.owned_json)
    if not owned:
        return 0
    seq = max(load_seq(paths), int(time.time() * 1000))
    released, kept = 0, {}
    for terminal_id, entry in owned.items():
        seq += 1
        try:
            herdr.release_agent(entry["pane_id"], SOURCE, entry["kind"], seq)
            released += 1
        except HerdrUnavailable:
            kept[terminal_id] = entry
        except (HerdrError, KeyError, TypeError):
            pass  # pane gone or entry malformed: nothing left to release
    save_seq(paths, seq)
    write_json(paths.owned_json, kept)
    out(f"agent-screen-reporter: released {released} leftover registration(s)"
        + (f"; {len(kept)} kept (server unreachable)" if kept else ""))
    return released


def stop(herdr: Any, paths: Paths, out: Callable[[str], None] = print,
         sleep: Callable[[float], None] = time.sleep, wait_s: float = 10.0,
         kill: Callable[[int, int], None] = os.kill,
         inspector: Optional[ProcInspector] = None) -> int:
    inspector = inspector or ProcInspector()
    if not lock_is_held(paths.reporter_lock):
        remove(paths.reporter_json)
        out("agent-screen-reporter: not running")
        release_leftovers(herdr, paths, out)  # a crashed reporter may have left some
        return 0
    info = read_json(paths.reporter_json)
    if not is_reporter(info, inspector):
        out(f"agent-screen-reporter: pid {info.get('pid', '?')} is not a verified reporter process; not signalling")
        return 1
    pid = int(info["pid"])

    def wait_released(seconds: float) -> bool:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if not lock_is_held(paths.reporter_lock):
                return True
            sleep(0.2)
        return not lock_is_held(paths.reporter_lock)

    # SIGTERM: the reporter releases its registrations and exits.
    try:
        kill(pid, signal.SIGTERM)
    except OSError:
        pass
    if wait_released(wait_s):
        out(f"agent-screen-reporter: stopped (pid {pid})")
        return 0
    try:
        kill(pid, signal.SIGKILL)
    except OSError:
        pass
    if wait_released(3.0):
        release_leftovers(herdr, paths, out)
        out(f"agent-screen-reporter: killed unresponsive reporter (pid {pid})")
        return 0
    out(f"agent-screen-reporter: reporter pid {pid} is still running")
    return 1


def status(cfg: Config, herdr: Any, paths: Paths, out: Callable[[str], None] = print,
           inspector: Optional[ProcInspector] = None) -> int:
    inspector = inspector or ProcInspector()
    running = lock_is_held(paths.reporter_lock)
    info = read_json(paths.reporter_json) if running else {}
    owned = read_json(paths.owned_json) if running else {}
    state = "not running"
    if running:
        state = f"running headless (pid {info.get('pid', '?')}, parent {info.get('parent_pid', '?')})"
        if is_reporter(info, inspector) and is_orphaned(info, inspector):
            state += " - ORPHANED, exiting"
    out(f"server socket : {herdr.socket_path}")
    out(f"reporter      : {state}")
    out(f"config        : {cfg.path or 'none (defaults)'}")
    for pane_id, kind in sorted(cfg.pane_kinds.items()):
        out(f"  mapping     : {pane_id} = {kind}")
    for w in cfg.warnings:
        out(f"  warning     : {w}")
    out(f"callsigns     : {'on (' + describe(cfg.callsign_codes) + ')' if cfg.callsigns else 'off'}")
    out(f"registrations : {len(owned)} owned by source {SOURCE}")
    for entry in owned.values():
        out(f"  {entry.get('pane_id')}: {entry.get('kind')} {entry.get('state')}")
    out(f"log           : {paths.log_file}")
    return 0


def scan(cfg: Config, herdr: Herdr, out: Callable[[str], None] = print,
         paths: Optional[Paths] = None) -> int:
    """One read-only pass: show what the reporter would do. Never reports."""
    cfg.claim_after_polls = 1
    classifier = Classifier(lambda path, kind: herdr.explain_file(path, kind, timeout=10), None)
    engine = Engine(herdr=herdr, classifier=classifier, cfg=cfg, process_snapshot=procs.snapshot, dry_run=True)
    decisions = engine.poll()
    out(f"{'pane':<12} {'kind':<9} {'via':<8} {'process':<8} {'action':<9} {'state':<8} rule / note")
    for d in decisions:
        action = {"report": "would-rep"}.get(d.action, d.action)
        out(f"{d.pane_id:<12} {d.kind or '-':<9} {d.reason or '-':<8} {d.process:<8} {action:<9} "
            f"{d.state or '-':<8} {d.rule or d.note}")
    if cfg.callsigns and cfg.callsign_codes:
        present = presence_check(cfg, herdr)
        agents = herdr.list_agents()
        last_numbers = load_callsign_numbers(paths) if paths is not None else None
        phantoms = {pane_id for pane_id, kind, _ in plan(agents, cfg.callsign_codes,
                                                        last_numbers=last_numbers)
                    if present is not None and present(pane_id, kind) is False}
        names = plan(agents, cfg.callsign_codes, skip=phantoms, last_numbers=last_numbers)
        out(f"callsigns: {len(names)} unnamed agent(s) would be named")
        for pane_id, kind, name in names:
            out(f"  {pane_id:<12} {kind:<9} -> {name}")
        for pane_id, kind in sorted((a["pane_id"], a["agent"]) for a in agents if a.get("pane_id") in phantoms):
            out(f"  {pane_id:<12} {kind:<9} skipped: no {kind} process in the pane (phantom)")
    return 0
