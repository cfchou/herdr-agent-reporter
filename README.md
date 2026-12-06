# Agent Screen Reporter (Herdr plugin)

`local.agent-screen-reporter` solves two problems in my Herdr setup:

1. **Detecting and reporting wrapped coding agents that Herdr cannot see on its
   own.** Herdr recognises an agent by the pane's foreground process. When an
   agent runs behind a wrapper (for example `atuin pty-proxy`, which owns the
   pane and runs the shell and agent in its own pty), the foreground process is
   the wrapper and the sidebar shows no agent. This reporter discovers wrapped
   agents, reads each pane's detection screen, classifies it with Herdr's
   **installed** detection manifests (`herdr agent explain --file … --agent …`),
   and publishes the result with
   `herdr pane report-agent --source agent-screen-reporter`. It contains no
   lifecycle rules of its own. Supported kinds: `opencode`, `claude`, `codex`,
   `grok`, `agy`. States: `idle`, `working`, `blocked`, `unknown`.

   - Related open Herdr issues:
     [herdrdev/herdr#803](https://github.com/herdrdev/herdr/issues/803) (wrapped
     agents, including `atuin pty-proxy`, `devenv`, `iris`, and editor
     terminals),
     [herdrdev/herdr#4837](https://github.com/herdrdev/herdr/issues/4837)
     (`pane.report_agent` ignored after an `agent_session` is recorded when the
     foreground process is unrecognised), and
     [herdrdev/herdr#5191](https://github.com/herdrdev/herdr/issues/5191)
     (wrappers that `exec` the agent after the 8 s acquisition window).
   - This workaround may still not work in some cases — for example, agents
     whose Herdr hook records an `agent_session` on the pane, states detected
     only from OSC titles/progress, or wrapped agents without a distinctive
     title, label, or mapping (see [Limitations](#limitations)).

2. **Automatically assigning short callsigns to unnamed live agents.** As soon
   as Herdr reports any unnamed live agent (whether detected natively by Herdr,
   via hooks, by this reporter, or by another plugin), the reporter gives it the
   unique, monotonically increasing `<code><n>` **callsign** such as `oc1` or
   `cc2`, while
   preserving custom names and skipping phantom sessions (see
   [Callsigns](#callsigns)).

It runs **headless**: no pane, no tab. The `[[startup]]` command itself is the
reporter, a child process of the Herdr server.

Requirements: Herdr 0.9.5+, macOS or Linux, Python 3.9+ (standard library
only; `/usr/bin/python3` on macOS is enough).

## Install

```sh
herdr plugin link /path/to/herdr-agent-reporter
herdr plugin action invoke start --plugin local.agent-screen-reporter   # or restart Herdr
```

After that, every server start runs the reporter.

Optional config (pane-id mappings, intervals):

```sh
dir=$(herdr plugin config-dir local.agent-screen-reporter)
mkdir -p "$dir" && cp examples/config.toml "$dir/config.toml"   # then edit
```

Mappings take priority over everything else:

```toml
[pane_kinds]
"w33:p12" = "opencode"   # ids from `herdr pane list`
"w2H:p8"  = "unknown"    # registered as agent "unknown", state "unknown"
```

The reporter reads the config at start: run the stop action, then the start
action, after editing.

## Operate

| Task | Command |
|---|---|
| Start (exits at once if one runs) | `herdr plugin action invoke start --plugin local.agent-screen-reporter` |
| Stop (releases its registrations) | `herdr plugin action invoke stop --plugin local.agent-screen-reporter` |
| Status | `herdr plugin action invoke status --plugin local.agent-screen-reporter`, then `herdr plugin log list --plugin local.agent-screen-reporter --limit 1` |
| Dry run: what would be reported | `sh bin/agent-screen-reporter scan` (read-only) |
| Uninstall | stop first, then `herdr plugin unlink local.agent-screen-reporter` |

Run **stop before disabling or unlinking** the plugin: Herdr does not stop a
running plugin command when the plugin is removed. Without a server,
`sh bin/agent-screen-reporter stop` from any terminal does the same.

The log, `~/.local/state/herdr/plugins/local.agent-screen-reporter/reporter-<server>.log`,
has one line per change: pane, kind, state, rule id, and how the kind was
found. Screen contents are never logged.

## How a pane is handled

1. A pane where Herdr already shows an agent this source did not register
   (native detection, hook integrations, other plugins) is left alone. A
   mapping does not override it. If another source takes over a pane, the
   reporter stops reporting there without releasing.
2. Kind: `[pane_kinds]` mapping, then the terminal title, then the pane label.
   Title and label patterns are conservative (`OC | …`, `✳ …`, `… - grok`,
   a label that is exactly a kind name, …). No reliable kind means no report.
3. Process evidence: the agent must run somewhere under the pane's process
   tree (through the wrapper), and must not be the pane's foreground process
   (Herdr detects that case itself). A pane the reporter (or the reporter
   before it) owned keeps its kind while that agent process runs, even
   without a title.
4. A new pane is reported after `claim_after_polls` polls. After that, a
   report is sent only when the state changes.
5. The registration is released (`release-agent`, same source) when the agent
   process exits, after `release_after_polls` polls without evidence, and for
   all owned panes when the reporter is stopped.
6. A pane where a hook integration recorded an agent session (Herdr shows an
   `agent_session` from e.g. `herdr:claude`) is left to Herdr: Herdr 0.9.5
   ignores every `report-agent` on such a pane while it sees no live agent
   there, from any source. A registration of ours that predates the session
   is released rather than left frozen.
7. After each report the reporter reads the pane back. If Herdr did not apply
   the report, or the registration keeps vanishing (3 times in 60 s), the
   reporter pauses claims on that pane for 5 minutes instead of retrying
   every poll.
8. On its first poll, the reporter sends a release with its own source for
   every pane that shows an agent it did not resume. This clears leftovers
   of a reporter that was killed. Herdr applies a release only to the source
   that registered (verified on 0.9.5), so native and other registrations are
   not affected.

## Callsigns

Every unnamed live agent gets the name `<code><n>`. The code comes from the
agent's kind: `opencode` oc, `codex` cx, `claude` cc, `grok` gk, `agy` ag.
`n` is a unique, monotonically increasing positive number per code: one past
the highest number ever handed out for it. The high-water mark is kept per
server in `callsigns-<server>.json`, and any live name of the form
`<code><digits>` — a callsign from this reporter, a name another tool gave
out, or a user-chosen name — raises that code's counter too. Numbers are
never reused, not even when an
agent exits or a gap opens: with `oc1` and `oc3` live, the next OpenCode
agent becomes `oc4`, and after `oc1` exits the next one still counts up
rather than reusing `oc1`. Claude's code here is `cc` (the herdr-callsign
skill's `name-all.sh` used `cl`).

- **Which agents**: all of them, whatever registered them: Herdr's own
  detection, hook integrations, this reporter, other plugins.
- **Named agents keep their name**, callsign or not.
  `herdr agent start reviewer …` keeps `reviewer`: Herdr sets that name
  before it announces the agent.
- **How fast**: the reporter keeps one `events.subscribe` connection open and
  names agents on each `pane.agent_detected` event. Measured on 0.9.5: about
  70 ms after the reporter registers a wrapped agent; in the same second for
  an agent Herdr detects itself. At start it names the agents already there.
- **Phantoms are skipped.** After a live handoff, Herdr 0.9.5 shows an agent
  in every pane that still carries a hook's session record, even when only a
  shell runs there. Before naming an agent, the reporter looks for its process
  in the pane (foreground, then the process tree under a wrapper). A missing
  process means no name; the log says so once, and the pane is checked again
  every 30 s and on each event. A failed lookup does not block the name.
  For a kind whose executable has a different name than the kind itself, add
  it to `[process_names]` (otherwise the kind name itself is looked for).
  `process_check = false` turns this off. (After a server *restart* Herdr
  instead starts `claude --resume <id>` in such a pane: a real agent, named.)
- **A taken name** (for example a pending `agent start oc1`) moves to the next
  number. After 3 taken names for one pane, that pane is tried again 30 s
  later; the other panes are still named. A pane whose rename failed for
  another reason waits 60 s.
- Herdr clears a name when the agent exits or its registration is released;
  the counter still counts up, so the freed number is not reused. Names
  survive state updates and a live handoff (observed on 0.9.5).
- Turn it off with `callsigns = false`, or add/override codes in
  `[callsign_codes]` (see `examples/config.toml`). Changes are picked up
  after restarting the reporter. `scan` lists the names it would give.

```toml
[callsign_codes]
gemini = "gm"         # add any Herdr agent kind (`herdr agent start --help`)
devin = "dv"
grok = ""             # "" leaves a kind unnamed

[process_names]       # only needed when the binary name differs from the kind
gemini = ["gemini-cli"]
```

## Lifecycle (verified on Herdr 0.9.5)

- **One reporter per server**: an exclusive `flock` per server socket. A new
  reporter (startup again, the start action, a manual run) that finds a
  healthy one prints `already running (pid N)` and exits.
- **Herdr never stops it.** Not on server stop, live handoff or plugin unlink;
  the process is orphaned instead. So the reporter watches its parent: when
  the server that started it goes away, it exits within about a second,
  **without** releasing (the server is gone, or the handoff already dropped
  every registration; a late release could remove its successor's).
- **Live handoff**: the new server runs startup while the old one is still
  alive. The new reporter sees that the existing one belongs to the previous
  server, waits for it to exit, then sends it `SIGUSR1` ("exit quietly": no
  releases, saved state kept) and `SIGKILL` if needed, and takes over. Herdr drops all registrations and titles during the handoff; the new
  reporter re-claims the panes its predecessor owned from process evidence.
- **Server restart**: startup starts a fresh reporter. Saved ownership is
  only resumed for identical terminal ids, which a restart never keeps.
- **Stop**: `SIGTERM` to the recorded pid, only after checking that it is a
  live `agent_screen_reporter` process with the recorded start time (a reused
  pid is never signalled). It releases its registrations and exits. If it
  does not exit in 10 s, `stop` kills it and releases what it left.
- **Crash**: the next reporter resumes or sweeps what the crashed one left;
  `stop` with no reporter running releases what a crashed one left, too.
- **Sequence numbers** are saved per server (`seq-<server>.json`), so reports
  stay ordered across restarts and backwards clock steps.
- **Callsign thread**: stops with the reporter. It renames nothing after a
  stop signal, a takeover (`SIGUSR1`) or the loss of its parent server.

## Tests and validation

```sh
python3 -m unittest discover -s tests -t .
```

- `tests/test_fixtures.py` classifies `tests/fixtures/screens/<kind>-<state>.txt`
  with the installed manifests (skipped when `herdr` is missing).
- `tests/test_manifest.py` checks `herdr-plugin.toml` against the installed
  `herdr api schema --json`.
- Engine and lifecycle tests use a fake Herdr that reproduces the registration
  rules measured on a live 0.9.5 server.

End to end, use an isolated server so your own session is untouched (keep the
path short: macOS socket paths are limited to 104 bytes):

```sh
export XDG_CONFIG_HOME=/tmp/asr/xdg XDG_STATE_HOME=/tmp/asr/state
unset HERDR_SOCKET_PATH HERDR_PANE_ID HERDR_ENV
herdr server &                      # headless test server
herdr plugin link "$PWD"            # registry under /tmp/asr/xdg only
herdr workspace create --label t --no-focus
herdr plugin action invoke start --plugin local.agent-screen-reporter
# run a wrapped agent in a test pane, e.g.  script -q /dev/null opencode
herdr server stop
```

## Limitations

- **Agents whose Herdr hook records sessions cannot be reported when
  wrapped.** The Claude, Codex, Grok and Antigravity integrations
  (`herdr integration status`) record an agent session for the pane they run
  in. Behind a wrapper, Herdr 0.9.5 then shows no agent and ignores reports
  for that pane from every source, including this plugin (verified). The
  record also stays after the agent exits. The reporter detects this and
  leaves those panes alone (Herdr shows no agent there, so they get no
  callsign either). Agents without such a record (for example
  OpenCode here, or any agent whose integration is not installed) are
  reported normally. Whether to uninstall an integration for agents you run
  behind a wrapper is your call; this plugin does not change it.

- `explain --file` evaluates screen text only. Manifest rules on the OSC
  title or OSC progress never match here, so states that only those rules see
  fall back to `idle`.
- Discovery depends on titles or labels, or a mapping. Codex has no
  distinctive title, so a wrapped Codex needs a label or a mapping. Titles
  are empty after a live handoff until the agent sets one again: panes the
  previous reporter owned are re-claimed from process evidence, but after an
  explicit stop and start (which clears that state) they wait for a title.
- Headless supervision is the reporter's own: it exits when its parent server
  goes away, and `stop` signals it. Herdr itself never ends it. While it runs
  it holds one of Herdr's 32 concurrent plugin-command slots, and
  `herdr plugin log list` shows the startup entry as `running`.
- With `process_check = false`, only titles, labels and mappings decide
  presence; a stale title can keep a registration until it changes.
- Process matching uses `ps` command lines (executable name, or the script
  name after an interpreter). An agent started under another name needs
  `[process_names]`.
- Pane-id mappings follow Herdr ids; a pane moved to another workspace gets a
  new id. A mapped `unknown` pane stays registered while the pane exists.
- Detection screens are written to a private temp file (mode 0600) for each
  `explain` call (plugin state dir; `scan` uses the system temp dir) and
  removed right after.
