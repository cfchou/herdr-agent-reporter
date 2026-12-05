"""Command line: ``python3 -m agent_screen_reporter <command>``.

Commands:
  run     the headless reporter; exits at once if one already runs for this
          server ([[startup]] and the "start" action run this)
  start   same as run
  stop    signal the running reporter; it releases its registrations and exits
  status  show reporter, config and owned registrations
  scan    one read-only pass showing what the reporter would report
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import __version__
from . import config as config_mod
from .herdr import Herdr, HerdrUnavailable
from . import lifecycle


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-screen-reporter", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--config", help="config file (default: Herdr plugin config dir/config.toml)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="run the headless reporter (exits if one already runs)")
    sub.add_parser("start", help="same as run")
    sub.add_parser("stop", help="stop the reporter")
    sub.add_parser("status", help="show reporter status")
    sub.add_parser("scan", help="read-only pass over all panes")
    args = parser.parse_args(argv)

    cfg = config_mod.load(args.config)
    herdr = Herdr()
    paths = lifecycle.Paths.for_server(herdr.socket_path)

    if args.command in ("run", "start"):
        return lifecycle.run(cfg, herdr, paths)
    if args.command == "stop":
        return lifecycle.stop(herdr, paths)
    if args.command == "status":
        return lifecycle.status(cfg, herdr, paths)
    try:
        return lifecycle.scan(cfg, herdr, paths=paths)
    except HerdrUnavailable as exc:
        print(f"agent-screen-reporter: Herdr API not reachable: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
