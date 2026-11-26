import itertools
import unittest

from tests.fakes import Clock, FakeClassifier, FakeHerdr, FakePane, table

from agent_screen_reporter import SOURCE
from agent_screen_reporter.classify import Classifier
from agent_screen_reporter.config import Config
from agent_screen_reporter.engine import Engine, MutationBlocked, StopRequested
from agent_screen_reporter.herdr import HerdrUnavailable

OC_TITLE = "OC | fix the tests"
_WALL = itertools.count(1)  # one rising wall clock shared by every engine, as in real time
SHELL_TITLE = "me@host:~/project"


def make_engine(herdr, procs=None, persisted=None, classifier=None, **overrides):
    cfg = Config()
    cfg.claim_after_polls = 1
    cfg.process_check = False
    for key, value in overrides.items():
        setattr(cfg, key, value)
    clock = Clock()
    holder = {"table": procs}
    engine = Engine(
        herdr=herdr,
        classifier=classifier or FakeClassifier(),
        cfg=cfg,
        process_snapshot=lambda: holder["table"],
        clock=clock,
        wall_ms=lambda: next(_WALL),
        persisted=dict(persisted or {}),
    )
    engine.test_clock = clock
    engine.test_procs = holder
    return engine


class ReportingTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()
        self.pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))

    def test_reports_only_when_state_changes(self):
        e = make_engine(self.h)
        e.poll()
        e.poll()
        self.pane.screen = "STATE:working:other_rule"  # screen changed, same state
        e.poll()
        self.assertEqual(self.h.mutations(), [("report", "w1:p1", SOURCE, "opencode", "working")])
        self.pane.screen = "STATE:idle"
        e.poll()
        self.assertEqual(self.h.mutations()[-1], ("report", "w1:p1", SOURCE, "opencode", "idle"))
        self.assertEqual(len(self.h.mutations()), 2)
        self.assertEqual(self.h.view("w1:p1").agent_status, "idle")

    def test_supports_blocked_state(self):
        self.pane.screen = "STATE:blocked"
        make_engine(self.h).poll()
        self.assertEqual(self.h.regs["w1:p1"]["state"], "blocked")

    def test_claim_waits_for_configured_polls(self):
        e = make_engine(self.h, claim_after_polls=3)
        e.poll()
        e.poll()
        self.assertEqual(self.h.mutations(), [])
        e.poll()
        self.assertEqual(len(self.h.mutations("report")), 1)

    def test_unchanged_screen_is_not_reclassified(self):
        clf = FakeClassifier()
        e = make_engine(self.h, classifier=clf)
        for _ in range(4):
            e.poll()
        self.assertEqual(len(clf.calls), 1)

    def test_seq_increases_even_if_clock_goes_back(self):
        e = make_engine(self.h)
        walls = iter([500, 400, 300])
        e.wall_ms = lambda: next(walls)
        self.assertEqual([e.next_seq(), e.next_seq(), e.next_seq()], [500, 501, 502])

    def test_skip_state_update_keeps_previous_state(self):
        e = make_engine(self.h)
        e.poll()
        self.pane.screen = "SKIP transcript viewer"
        e.poll()
        self.assertEqual(len(self.h.mutations()), 1)
        self.assertEqual(self.h.regs["w1:p1"]["state"], "working")

    def test_dry_run_never_mutates(self):
        e = make_engine(self.h)
        e.dry_run = True
        decisions = e.poll()
        self.assertEqual(self.h.mutations(), [])
        self.assertEqual([d.action for d in decisions], ["report"])


class KindSelectionTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()

    def test_explicit_mapping_beats_title(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:idle"))
        make_engine(self.h, pane_kinds={"w1:p1": "codex"}).poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "codex")

    def test_label_used_when_title_has_no_kind(self):
        self.h.add(FakePane("w1:p1", "t1", title=SHELL_TITLE, label="grok: refactor", screen="STATE:idle"))
        make_engine(self.h).poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "grok")

    def test_plain_shell_is_ignored(self):
        self.h.add(FakePane("w1:p1", "t1", title=SHELL_TITLE, label="build", screen="STATE:working"))
        decisions = make_engine(self.h).poll()
        self.assertEqual(self.h.mutations(), [])
        self.assertEqual(decisions[0].action, "none")

    def test_unknown_mapping_reports_unknown_without_explain(self):
        explained = []
        clf = Classifier(lambda path, kind: explained.append(kind) or {})
        self.h.add(FakePane("w1:p1", "t1", title=SHELL_TITLE, screen="anything"))
        make_engine(self.h, classifier=clf, pane_kinds={"w1:p1": "unknown"}).poll()
        self.assertEqual(self.h.regs["w1:p1"], {"source": SOURCE, "agent": "unknown", "state": "unknown"})
        self.assertEqual(explained, [])

    def test_unknown_not_reported_when_disabled(self):
        self.h.add(FakePane("w1:p1", "t1", title=SHELL_TITLE))
        make_engine(self.h, pane_kinds={"w1:p1": "unknown"}, report_unknown=False).poll()
        self.assertEqual(self.h.mutations(), [])

    def test_title_and_label_matching_can_be_disabled(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, label="claude"))
        make_engine(self.h, title_matching=False, label_matching=False).poll()
        self.assertEqual(self.h.mutations(), [])


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()

    def test_native_registration_is_left_alone(self):
        self.h.add(FakePane("w1:p1", "t1", title="✳ Claude Code", native="claude", native_status="working",
                            screen="STATE:idle"))
        e = make_engine(self.h)
        e.poll()
        self.h.panes["w1:p1"].title = SHELL_TITLE  # evidence gone: still no release
        e.poll()
        self.assertEqual(self.h.mutations(), [])

    def test_mapping_does_not_override_native_registration(self):
        self.h.add(FakePane("w1:p1", "t1", native="codex", screen="STATE:working"))
        make_engine(self.h, pane_kinds={"w1:p1": "codex"}).poll()
        self.assertEqual(self.h.mutations(), [])

    def test_other_source_registration_is_never_released(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:idle"))
        self.h.report_agent("w1:p1", "herdr:opencode", "opencode", "working", 1)
        e = make_engine(self.h)
        e.poll()
        self.h.panes["w1:p1"].title = SHELL_TITLE
        e.poll()
        e.poll()
        self.assertEqual(self.h.mutations()[1:], [])  # only the setup report
        self.assertEqual(self.h.regs["w1:p1"]["source"], "herdr:opencode")

    def test_takeover_with_other_label_makes_reporter_yield(self):
        pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(self.h)
        e.poll()
        self.h.report_agent("w1:p1", "other", "codex", "blocked", 10**15)
        e.poll()
        pane.screen = "STATE:idle"
        pane.title = SHELL_TITLE
        e.poll()
        e.poll()
        ours = [c for c in self.h.mutations() if c[2] == SOURCE]
        self.assertEqual(ours, [("report", "w1:p1", SOURCE, "opencode", "working")])
        self.assertEqual(self.h.regs["w1:p1"]["source"], "other")

    def test_takeover_with_same_label_detected_by_status(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(self.h)
        e.poll()
        self.h.report_agent("w1:p1", "herdr:opencode", "opencode", "blocked", 10**15)
        e.poll()
        e.poll()
        e.poll()
        ours = [c for c in self.h.mutations() if c[2] == SOURCE]
        self.assertEqual(len(ours), 1)
        self.assertFalse(e.tracks["t1"].owned)

    def test_session_source_from_other_integration_makes_reporter_yield(self):
        pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(self.h)
        e.poll()
        pane.session_source = "herdr:opencode"
        e.poll()
        self.assertFalse(e.tracks["t1"].owned)

    def test_vanished_registration_is_reclaimed(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(self.h, claim_after_polls=3)
        for _ in range(3):
            e.poll()
        del self.h.regs["w1:p1"]
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "opencode")
        self.assertEqual(len(self.h.mutations("report")), 2)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()
        self.pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))

    def test_release_after_title_evidence_disappears(self):
        e = make_engine(self.h, release_after_polls=2)
        e.poll()
        self.pane.title = SHELL_TITLE
        e.poll()
        self.assertIn("w1:p1", self.h.regs)  # one miss is tolerated
        e.poll()
        self.assertEqual(self.h.mutations()[-1], ("release", "w1:p1", SOURCE, "opencode"))
        self.assertNotIn("w1:p1", self.h.regs)
        e.poll()
        self.assertEqual(len(self.h.mutations("release")), 1)

    def test_pane_closed_drops_tracking_without_release(self):
        e = make_engine(self.h)
        e.poll()
        del self.h.panes["w1:p1"]
        e.poll()
        self.assertEqual(self.h.mutations("release"), [])
        self.assertEqual(e.owned(), {})

    def test_shutdown_releases_only_owned(self):
        self.h.add(FakePane("w1:p2", "t2", native="claude"))
        e = make_engine(self.h)
        e.poll()
        self.assertEqual(e.shutdown(), 1)
        self.assertEqual(self.h.mutations("release"), [("release", "w1:p1", SOURCE, "opencode")])

    def test_fast_shutdown_releases_over_socket(self):
        e = make_engine(self.h)
        e.poll()
        self.assertEqual(e.shutdown(fast=True), 1)
        self.assertIn(("api-release", "w1:p1", SOURCE, "opencode"), self.h.calls)
        self.assertEqual(self.h.mutations("release"), [])  # no CLI child at shutdown
        self.assertNotIn("w1:p1", self.h.regs)

    def test_stop_mid_poll_keeps_tracks_for_shutdown(self):
        self.h.add(FakePane("w1:p2", "t2", title="✳ Claude Code", screen="STATE:idle"))
        e = make_engine(self.h)
        e.poll()
        stop = {"now": False}
        e.should_stop = lambda: stop["now"]
        stop["now"] = True
        with self.assertRaises(StopRequested):
            e.poll()
        self.assertEqual(e.shutdown(fast=True), 2)
        self.assertEqual(self.h.regs, {})

    def test_shutdown_with_server_gone_does_not_hang(self):
        e = make_engine(self.h)
        e.poll()
        self.h.down = True
        self.assertEqual(e.shutdown(), 0)
        self.assertEqual(e.owned(), {})


class ProcessEvidenceTests(unittest.TestCase):
    """Pane w1:p1 wraps the agent in a pty proxy (pid 10), like `atuin pty-proxy`."""

    def setUp(self):
        self.h = FakeHerdr()
        self.pane = self.h.add(FakePane(
            "w1:p1", "t1", title=OC_TITLE, screen="STATE:working", shell_pid=10,
            foreground=[["atuin", "pty-proxy", "--shell", "/bin/zsh"]],
        ))
        self.procs = table((10, 1, "atuin pty-proxy --shell /bin/zsh"), (11, 10, "/bin/zsh -l"),
                           (12, 11, "/Users/me/.opencode/bin/opencode"))

    def test_claims_when_agent_runs_behind_wrapper(self):
        make_engine(self.h, self.procs, process_check=True).poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "opencode")

    def test_stale_title_without_process_is_not_claimed(self):
        procs = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"))
        make_engine(self.h, procs, process_check=True).poll()
        self.assertEqual(self.h.mutations(), [])

    def test_release_when_agent_process_exits(self):
        e = make_engine(self.h, self.procs, process_check=True, release_after_polls=5)
        e.poll()
        e.test_procs["table"] = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"))
        e.test_clock.tick(10)
        e.poll()
        self.assertEqual(self.h.mutations()[-1], ("release", "w1:p1", SOURCE, "opencode"))

    def test_kind_sticks_while_process_runs(self):
        e = make_engine(self.h, self.procs, process_check=True)
        e.poll()
        self.pane.title = "⠧ thinking"  # spinner title: no kind by itself
        e.test_clock.tick(10)
        e.poll()
        e.poll()
        self.assertEqual(self.h.mutations("release"), [])

    def test_foreground_agent_is_left_to_native_detection(self):
        self.pane.foreground = [["/Users/me/.opencode/bin/opencode"]]
        make_engine(self.h, self.procs, process_check=True).poll()
        self.assertEqual(self.h.mutations(), [])

    def test_interpreter_launched_agent_counts(self):
        procs = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"),
                      (12, 11, "node /usr/lib/node_modules/@openai/codex/bin/codex.js"))
        self.pane.title = SHELL_TITLE
        make_engine(self.h, procs, process_check=True, pane_kinds={"w1:p1": "codex"}).poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "codex")


class SweepAndGuardTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()

    def test_first_poll_sweeps_leftovers_of_this_source_only(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        self.h.add(FakePane("w1:p2", "t2", native="claude"))
        self.h.add(FakePane("w1:p3", "t3", title=SHELL_TITLE))
        self.h.report_agent("w1:p1", SOURCE, "opencode", "blocked", 0)       # left by a killed reporter
        self.h.report_agent("w1:p3", "herdr:codex", "codex", "working", 5)   # another integration
        e = make_engine(self.h)
        e.sweep_leftovers = True
        e.poll()
        self.assertNotIn("w1:p1", self.h.regs)                               # leftover cleared
        self.assertEqual(self.h.view("w1:p2").agent, "claude")               # native untouched
        self.assertEqual(self.h.regs["w1:p3"]["source"], "herdr:codex")       # other source untouched
        e.poll()
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"], {"source": SOURCE, "agent": "opencode", "state": "working"})
        sweeps = [c for c in self.h.mutations("release")]
        self.assertEqual(len(sweeps), 3)                                     # once per pane, first poll only

    def test_adopted_registration_is_not_swept(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        self.h.report_agent("w1:p1", SOURCE, "opencode", "working", 0)
        e = make_engine(self.h, persisted={"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        e.sweep_leftovers = True
        e.poll()
        self.assertEqual(self.h.mutations("release"), [])
        self.assertTrue(e.tracks["t1"].owned)

    def test_no_report_or_release_once_server_is_gone(self):
        pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(self.h)
        e.poll()
        gone = {"now": True}
        e.can_mutate = lambda: not gone["now"]
        pane.screen = "STATE:idle"
        with self.assertRaises(MutationBlocked):
            e.poll()
        self.assertEqual(e.shutdown(fast=True), 0)
        self.assertEqual(len(self.h.mutations()), 1)                         # only the first report
        self.assertEqual(self.h.regs["w1:p1"]["state"], "working")


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()

    def test_ownership_follows_moved_pane(self):
        self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(self.h)
        e.poll()
        self.h.move("w1:p1", "w3:p4")
        e.poll()
        self.h.panes["w3:p4"].title = SHELL_TITLE
        e.poll()
        e.poll()
        self.assertEqual(self.h.mutations("report"), [("report", "w1:p1", SOURCE, "opencode", "working")])
        self.assertEqual(self.h.mutations("release"), [("release", "w3:p4", SOURCE, "opencode")])


class RestartAndReconnectTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()
        self.pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))

    def test_resumes_own_registration_after_reporter_restart(self):
        first = make_engine(self.h)
        first.poll()
        saved = first.owned()
        second = make_engine(self.h, persisted=saved)
        second.poll()
        self.assertEqual(len(self.h.mutations("report")), 1)  # no duplicate report
        self.pane.title = SHELL_TITLE
        second.poll()
        second.poll()
        self.assertEqual(self.h.mutations("release"), [("release", "w1:p1", SOURCE, "opencode")])

    def test_does_not_adopt_after_server_restart(self):
        # A restart gives restored panes new terminal ids; a native agent there
        # must not be mistaken for an old registration of ours.
        self.h.regs.clear()
        self.pane.terminal_id = "t1-new"
        self.pane.native = "opencode"
        e = make_engine(self.h, persisted={"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        e.poll()
        self.pane.title = SHELL_TITLE
        e.poll()
        e.poll()
        self.assertEqual(self.h.mutations(), [])

    def test_server_unavailable_keeps_state_and_avoids_duplicates(self):
        e = make_engine(self.h)
        e.poll()
        self.h.down = True
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        self.h.down = False
        e.poll()
        self.assertEqual(len(self.h.mutations("report")), 1)
        self.assertTrue(e.tracks["t1"].owned)

    def _wrapped(self):
        self.pane.shell_pid = 10
        self.pane.foreground = [["atuin", "pty-proxy"]]
        return table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"), (12, 11, "opencode"))

    def test_live_handoff_reclaims_from_process_evidence(self):
        e = make_engine(self.h, self._wrapped(), process_check=True)
        e.poll()
        self.h.handoff()
        e.test_clock.tick(10)
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"], {"source": SOURCE, "agent": "opencode", "state": "working"})
        self.assertEqual(len(self.h.mutations("report")), 2)
        self.assertEqual(self.h.mutations("release"), [])

    def test_successor_after_handoff_reclaims_via_hint_and_process(self):
        procs = self._wrapped()
        first = make_engine(self.h, procs, process_check=True)
        first.poll()
        saved = first.owned()
        self.h.handoff()  # headless: the reporter itself is replaced too
        second = make_engine(self.h, procs, persisted=saved, process_check=True, claim_after_polls=2)
        second.wall_ms = lambda: 10**6  # a later process: its wall-clock seq is higher
        second.sweep_leftovers = True
        second.poll()
        second.poll()
        self.assertEqual(self.h.regs["w1:p1"], {"source": SOURCE, "agent": "opencode", "state": "working"})
        self.assertEqual(second.tracks["t1-h"].hint, None)

    def test_first_poll_overwrites_predecessor_state(self):
        saved = []
        e = make_engine(self.h, persisted={"old": {"pane_id": "w9:p9", "kind": "codex", "state": "idle"}})
        e.on_owned_change = saved.append
        self.pane.title = SHELL_TITLE
        e.poll()
        self.assertEqual(saved, [{}])

    def test_hint_without_process_claims_nothing(self):
        procs = self._wrapped()
        first = make_engine(self.h, procs, process_check=True)
        first.poll()
        saved = first.owned()
        self.h.handoff()
        no_agent = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"))
        second = make_engine(self.h, no_agent, persisted=saved, process_check=True)
        second.poll()
        second.poll()
        self.assertNotIn("w1:p1", self.h.regs)
        self.assertIsNone(second.tracks["t1-h"].hint)

    def test_live_handoff_keeping_registrations_stays_owned(self):
        e = make_engine(self.h, self._wrapped(), process_check=True)
        e.poll()
        self.h.handoff(keep_registrations=True)
        e.test_clock.tick(10)
        e.poll()
        self.assertEqual(len(self.h.mutations("report")), 1)
        e.test_procs["table"] = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"))
        e.test_clock.tick(10)
        e.poll()
        self.assertEqual(self.h.mutations("release"), [("release", "w1:p1", SOURCE, "opencode")])

    def test_release_retried_after_reconnect(self):
        e = make_engine(self.h, release_after_polls=1)
        e.poll()
        self.pane.title = SHELL_TITLE
        real_release = self.h.release_agent

        def flaky(*a, **k):
            self.h.release_agent = real_release
            raise HerdrUnavailable("handoff")

        self.h.release_agent = flaky
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        self.assertTrue(e.tracks["t1"].owned)
        e.poll()
        self.assertNotIn("w1:p1", self.h.regs)



class ReviewRegressionTests(unittest.TestCase):
    """One test per finding of the agy review (round 1)."""

    def setUp(self):
        self.h = FakeHerdr()
        self.procs = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"), (12, 11, "opencode"),
                           (20, 1, "atuin pty-proxy"), (21, 20, "/bin/zsh -l"))
        self.oc = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working", shell_pid=10,
                                      foreground=[["atuin", "pty-proxy"]]))

    def test_1_interrupted_poll_keeps_a_fresh_claim(self):
        self.h.add(FakePane("w1:p2", "t2", title="✳ Claude Code", screen="STATE:idle"))
        self.h.read_failures.add("w1:p2")
        e = make_engine(self.h)
        with self.assertRaises(HerdrUnavailable):
            e.poll()                                  # claims w1:p1, then fails on w1:p2
        self.assertTrue(e.tracks["t1"].owned)
        self.h.read_failures.clear()
        e.poll()
        self.assertTrue(e.tracks["t1"].owned)         # not mistaken for a foreign registration
        self.assertEqual(e.shutdown(), 2)
        self.assertEqual(self.h.regs, {})

    def test_1_interrupted_first_poll_keeps_adoption(self):
        self.h.report_agent("w1:p1", SOURCE, "opencode", "working", 0)
        self.h.add(FakePane("w1:p2", "t2", title="✳ Claude Code", screen="STATE:idle"))
        self.h.read_failures.add("w1:p2")
        e = make_engine(self.h, persisted={"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        e.sweep_leftovers = True
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        self.h.read_failures.clear()
        e.poll()
        self.assertTrue(e.tracks["t1"].owned)
        self.assertEqual([c for c in self.h.mutations("release") if c[1] == "w1:p1"], [])  # never swept

    def test_2_first_mismatch_never_reports(self):
        e = make_engine(self.h)
        e.poll()
        self.h.report_agent("w1:p1", "herdr:opencode", "opencode", "blocked", 10**15)
        self.oc.screen = "STATE:blocked"              # our screen agrees with the new owner
        e.poll()
        e.poll()
        ours = [c for c in self.h.mutations("report") if c[2] == SOURCE]
        self.assertEqual(len(ours), 1)
        self.assertEqual(self.h.regs["w1:p1"]["source"], "herdr:opencode")

    def test_12_failed_process_check_is_retried_not_cached(self):
        e = make_engine(self.h, self.procs, process_check=True, release_after_polls=2)
        e.poll()
        self.oc.title = None                          # relies on process evidence now
        e.test_clock.tick(10)
        self.h.process_info_failures = 1
        e.poll()                                      # n/a once: one tolerated miss
        e.poll()                                      # retried at once: present
        self.assertEqual(self.h.mutations("release"), [])
        self.assertTrue(e.tracks["t1"].owned)

    def test_13a_owned_kind_kept_while_its_process_runs(self):
        e = make_engine(self.h, self.procs, process_check=True)
        e.poll()
        self.oc.title = "codex"                       # title now names another kind
        e.test_clock.tick(10)
        e.poll()
        self.assertEqual(self.h.mutations("release"), [])
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "opencode")

    def test_13b_ambiguous_title_resolved_by_process(self):
        self.oc.title = "OC | evaluate - grok"        # opencode and grok patterns
        make_engine(self.h, self.procs, process_check=True).poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "opencode")

    def test_13b_ambiguous_title_with_nothing_running_is_no_agent(self):
        self.h.add(FakePane("w1:p2", "t2", title="✳ notes - grok", screen="STATE:idle", shell_pid=20,
                            foreground=[["atuin", "pty-proxy"]]))
        make_engine(self.h, self.procs, process_check=True).poll()
        self.assertNotIn("w1:p2", self.h.regs)

    def test_13b_ambiguous_title_without_process_check_is_unknown(self):
        self.oc.title = "OC | evaluate - grok"
        make_engine(self.h).poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "unknown")

    def test_14_vanished_then_failed_poll_keeps_the_kind(self):
        e = make_engine(self.h, self.procs, process_check=True)
        e.poll()
        self.oc.title = None
        del self.h.regs["w1:p1"]                      # registration cleared outside
        self.h.read_failures.add("w1:p1")
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        self.h.read_failures.clear()
        e.test_clock.tick(10)
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "opencode")

    def test_11_1_seq_floor_and_hook(self):
        saved = []
        e = make_engine(self.h)
        e.seq_floor, e._last_seq = 10**13, 10**13     # an earlier run used a higher seq
        e.on_seq = saved.append
        e.poll()
        self.assertGreater(saved[-1], 10**13)

    def test_11_3_unsent_release_stays_owned(self):
        e = make_engine(self.h)
        e.poll()
        self.h.unsendable.add("w1:p1")
        self.assertEqual(e.shutdown(fast=True), 0)
        self.assertEqual(list(e.owned()), ["t1"])     # kept for the next reporter


class HookSessionTests(unittest.TestCase):
    """Seen on the real server: a Claude hook recorded a session on a wrapped
    pane; Herdr then ignored every report there and the reporter re-claimed
    the pane once per second (248 times in a few minutes)."""

    def setUp(self):
        self.h = FakeHerdr()
        self.pane = self.h.add(FakePane("w1:p1", "t1", title="✳ Claude Code", screen="STATE:idle",
                                        session_source="herdr:claude"))

    def test_session_pane_is_left_to_herdr(self):
        e = make_engine(self.h)
        for _ in range(3):
            decision = e.poll()[0]
        self.assertEqual(self.h.mutations("report"), [])
        self.assertEqual(decision.action, "skip")
        self.assertIn("herdr:claude recorded an agent session", decision.note)

    def test_registration_predating_the_session_is_released(self):
        self.pane.session_source = None
        e = make_engine(self.h)
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"]["source"], SOURCE)
        self.pane.session_source = "herdr:claude"
        e.poll()
        self.assertNotIn("w1:p1", self.h.regs)            # not left frozen at "idle"
        self.assertEqual(e.owned(), {})

    def test_ignored_report_pauses_claims(self):
        self.pane.session_source = None
        self.h.last_seq[("w1:p1", SOURCE)] = 10**18      # Herdr will ignore our seq
        e = make_engine(self.h)
        e.poll()
        e.poll()
        e.poll()
        self.assertEqual(len(self.h.mutations("report")), 1)  # tried once, then paused
        self.assertEqual(e.owned(), {})
        e.test_clock.tick(301)
        e.poll()
        self.assertEqual(len(self.h.mutations("report")), 2)  # retried after the pause

    def test_repeated_vanishing_pauses_claims(self):
        self.pane.session_source = None
        e = make_engine(self.h)
        e.poll()
        for _ in range(3):
            del self.h.regs["w1:p1"]                      # something keeps clearing it
            e.poll()
        reports = len(self.h.mutations("report"))
        e.poll()
        e.poll()
        self.assertEqual(len(self.h.mutations("report")), reports)  # no churn while paused


class Round2Tests(unittest.TestCase):
    """Findings of the agy verification pass (round 2)."""

    def setUp(self):
        self.h = FakeHerdr()
        self.pane = self.h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working", shell_pid=10,
                                        foreground=[["atuin", "pty-proxy"]]))
        self.procs = table((10, 1, "atuin pty-proxy"), (11, 10, "/bin/zsh -l"), (12, 11, "opencode"))

    def test_failed_sweep_is_retried(self):
        self.h.report_agent("w1:p1", SOURCE, "opencode", "blocked", 0)   # leftover of a killed reporter
        e = make_engine(self.h)
        e.sweep_leftovers = True
        real = self.h.release_agent

        def flaky(*a, **k):
            self.h.release_agent = real
            raise HerdrUnavailable("blip")

        self.h.release_agent = flaky
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        e.poll()
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"]["state"], "working")      # swept, then re-claimed

    def test_failed_check_keeps_the_hint(self):
        saved = {"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}}
        self.h.handoff()
        e = make_engine(self.h, self.procs, persisted=saved, process_check=True)
        self.h.process_info_failures = 1
        e.poll()                                                        # n/a: hint must survive
        self.assertEqual(e.tracks["t1-h"].hint, "opencode")
        e.poll()
        self.assertEqual(self.h.regs["w1:p1"]["agent"], "opencode")

    def test_outage_during_report_never_leaves_ours_foreign(self):
        e = make_engine(self.h)
        real = self.h.report_agent

        def applied_then_lost(*a, **k):
            real(*a, **k)                                               # Herdr applied it ...
            raise HerdrUnavailable("connection lost")                   # ... the reply was lost

        self.h.report_agent = applied_then_lost
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        self.h.report_agent = real
        self.pane.title = SHELL_TITLE
        e.poll()
        e.poll()
        self.assertNotIn("w1:p1", self.h.regs)                          # still ours, so released

    def test_outage_during_read_back_counts_as_applied(self):
        e = make_engine(self.h)
        self.h.get_pane = lambda pane_id: (_ for _ in ()).throw(HerdrUnavailable("blip"))
        e.poll()
        self.assertTrue(e.tracks["t1"].owned)


class Round3Tests(unittest.TestCase):
    def test_lost_state_update_is_resent_not_yielded(self):
        # agy round 3: owned "working"; the "idle" report is lost in an outage.
        h = FakeHerdr()
        pane = h.add(FakePane("w1:p1", "t1", title=OC_TITLE, screen="STATE:working"))
        e = make_engine(h)
        e.poll()
        real = h.report_agent

        def lost(*a, **k):
            raise HerdrUnavailable("never reached Herdr")

        h.report_agent = lost
        pane.screen = "STATE:idle"
        with self.assertRaises(HerdrUnavailable):
            e.poll()
        h.report_agent = real
        e.poll()
        e.poll()
        self.assertEqual(h.regs["w1:p1"], {"source": SOURCE, "agent": "opencode", "state": "idle"})
        self.assertTrue(e.tracks["t1"].owned)

if __name__ == "__main__":
    unittest.main()
