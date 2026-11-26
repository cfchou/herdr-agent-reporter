"""Process-tree evidence: is the agent still running somewhere under a pane?

Herdr's ``pane.process_info`` only lists the pane's *foreground* processes.
Behind a pty proxy those are the proxy, so the agent is found by walking the
descendants of the pane's shell pid in one ``ps`` snapshot.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set

from .kinds import process_matches


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    argv: Sequence[str]


class ProcessTable:
    def __init__(self, procs: Iterable[Proc]) -> None:
        self.by_pid: Dict[int, Proc] = {}
        self.children: Dict[int, List[int]] = {}
        for p in procs:
            self.by_pid[p.pid] = p
            self.children.setdefault(p.ppid, []).append(p.pid)

    def descendants(self, roots: Iterable[int], max_depth: int = 12) -> List[Proc]:
        out: List[Proc] = []
        seen: Set[int] = set()
        frontier = [(r, 0) for r in roots if r]
        while frontier:
            pid, depth = frontier.pop()
            if pid in seen:
                continue
            seen.add(pid)
            proc = self.by_pid.get(pid)
            if proc is not None:
                out.append(proc)
            if depth < max_depth:
                frontier.extend((c, depth + 1) for c in self.children.get(pid, ()))
        return out

    def find(self, roots: Iterable[int], names: Iterable[str]) -> Optional[Proc]:
        names = tuple(names)
        for proc in self.descendants(roots):
            if process_matches(proc.argv, names):
                return proc
        return None


def ps_env() -> Dict[str, str]:
    """A fixed locale, so ps output (e.g. lstart) does not depend on who runs it."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env.pop("COLUMNS", None)
    return env


def parse_ps(output: str) -> List[Proc]:
    procs: List[Proc] = []
    for line in output.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        # Arguments containing spaces cannot be recovered from ps output; the
        # executable name and first argument are what matching relies on.
        argv = parts[2].split() if len(parts) > 2 else []
        procs.append(Proc(pid, ppid, argv))
    return procs


def snapshot(run: Optional[Callable[..., "subprocess.CompletedProcess[bytes]"]] = None) -> Optional[ProcessTable]:
    """Return the current process table, or None when ps is unavailable."""
    run = run or subprocess.run
    try:
        res = run(
            ["ps", "-A", "-ww", "-o", "pid=,ppid=,args="],  # -ww: never truncate args
            env=ps_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return ProcessTable(parse_ps(res.stdout.decode("utf-8", "replace")))
