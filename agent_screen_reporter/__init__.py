"""Agent Screen Reporter: a screen-based lifecycle fallback for Herdr.

Herdr recognises agents by the pane's foreground process. When an agent runs
behind a wrapper such as a pty proxy, the foreground process is the wrapper and
Herdr never sees the agent. This package reads each pane's detection screen,
classifies it with Herdr's own installed detection manifests
(``herdr agent explain --file``), and reports the result with
``herdr pane report-agent --source agent-screen-reporter``.

It runs headless: the [[startup]] command itself is the reporter, a child
process of the Herdr server, with no pane or tab. It also gives every unnamed
live agent a callsign such as ``oc1`` as soon as Herdr reports it.

Standard library only; compatible with Python 3.9+.
"""

__version__ = "0.3.0"

PLUGIN_ID = "local.agent-screen-reporter"
SOURCE = "agent-screen-reporter"

SUPPORTED_KINDS = ("opencode", "claude", "codex", "grok", "agy")
UNKNOWN_KIND = "unknown"

# States `herdr pane report-agent --state` accepts.
REPORTABLE_STATES = ("idle", "working", "blocked", "unknown")
