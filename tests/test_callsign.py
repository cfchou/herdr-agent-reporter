"""Callsigns: naming rule, rename loop, event watcher, config."""

import logging
import unittest

from tests.fakes import Clock, FakeHerdr, FakePane, detected, table

from agent_screen_reporter import SOURCE
from agent_screen_reporter.callsign import (DEFAULT_CODES, CallsignWatch, Namer, agent_process_check,
                                            is_new_agent, parse_codes, plan)
from agent_screen_reporter.config import DEFAULT_PROCESS_NAMES
from agent_screen_reporter.config import from_mapping
from agent_screen_reporter.herdr import HerdrError, HerdrUnavailable


def a(pane, kind, name=None):
    return {"pane_id": pane, "agent": kind, "name": name}


class PlanTests(unittest.TestCase):
    """The rule of the herdr-callsign skill's name-all.sh."""

    def test_monotonic_number_per_code(self):
        agents = [a("w1:p1", "opencode"), a("w1:p2", "opencode", "oc1"), a("w1:p3", "claude"),
                  a("w1:p4", "claude", "cc2"), a("w1:p5", "opencode"), a("w1:p6", "agy"),
                  a("w1:p7", "devin")]
        self.assertEqual(plan(agents, DEFAULT_CODES), [
            ("w1:p1", "opencode", "oc2"), ("w1:p3", "claude", "cc3"),
            ("w1:p5", "opencode", "oc3"), ("w1:p6", "agy", "ag1")])

    def test_gaps_are_not_filled(self):
        agents = [a("w1:p1", "opencode", "oc1"), a("w1:p2", "opencode", "oc3"),
                  a("w1:p3", "opencode")]
        self.assertEqual(plan(agents, DEFAULT_CODES), [("w1:p3", "opencode", "oc4")])

    def test_last_numbers_are_the_floor(self):
        last = {"oc": 3, "bad": "x", "zero": 0, "bool": True}
        agents = [a("w1:p1", "opencode")]
        self.assertEqual(plan(agents, DEFAULT_CODES, last_numbers=last),
                         [("w1:p1", "opencode", "oc4")])
        self.assertEqual(last, {"oc": 3, "bad": "x", "zero": 0, "bool": True})  # not mutated

    def test_a_number_that_cannot_fit_a_name_is_ignored(self):
        huge = "oc" + "9" * 30                       # 32 chars; oc<huge+1> would not fit
        agents = [a("w1:p1", "opencode", huge), a("w1:p2", "opencode")]
        last = {}
        self.assertEqual(plan(agents, DEFAULT_CODES, last_numbers=last),
                         [("w1:p2", "opencode", "oc1")])
        self.assertEqual(last, {})

    def test_unicode_digits_do_not_count(self):
        agents = [a("w1:p1", "opencode", "oc٩"), a("w1:p2", "opencode")]  # ARABIC-INDIC 9
        self.assertEqual(plan(agents, DEFAULT_CODES), [("w1:p2", "opencode", "oc1")])

    def test_overlapping_code_prefixes(self):
        codes = {"claude": "cc", "custom": "c"}
        agents = [a("w1:p1", "claude", "cc5"), a("w1:p2", "custom"), a("w1:p3", "claude")]
        self.assertEqual(plan(agents, codes),
                         [("w1:p2", "custom", "c1"), ("w1:p3", "claude", "cc6")])

    def test_digit_ending_codes_match_longest_first(self):
        codes = {"a": "g", "b": "g2"}
        agents = [a("w1:p1", "b", "g21"), a("w1:p2", "a"), a("w1:p3", "b")]
        self.assertEqual(plan(agents, codes),                          # g21 is g2's #1, not g's #21
                         [("w1:p2", "a", "g1"), ("w1:p3", "b", "g22")])

    def test_named_agents_and_unknown_kinds_stay(self):
        agents = [a("w1:p1", "codex", "reviewer"), a("w1:p2", "unknown"), a("w1:p3", "pi"),
                  a("w1:p4", None), a("w1:p5", "grok", "")]
        self.assertEqual(plan(agents, DEFAULT_CODES), [("w1:p5", "grok", "gk1")])

    def test_any_live_name_counts_as_used(self):
        # "cx1" held by an agent of another kind still blocks cx1.
        agents = [a("w1:p1", "claude", "cx1"), a("w1:p2", "codex")]
        self.assertEqual(plan(agents, DEFAULT_CODES), [("w1:p2", "codex", "cx2")])

    def test_skip_and_reserved(self):
        agents = [a("w1:p1", "codex"), a("w1:p2", "codex")]
        self.assertEqual(plan(agents, DEFAULT_CODES, skip={"w1:p1"}, reserved={"cx1"}),
                         [("w1:p2", "codex", "cx2")])

    def test_no_leading_zero_and_double_digits(self):
        agents = [a(f"w1:p{i}", "codex", f"cx{i}") for i in range(1, 10)] + [a("w1:pZ", "codex")]
        self.assertEqual(plan(agents, DEFAULT_CODES), [("w1:pZ", "codex", "cx10")])

    def test_event_filter(self):
        self.assertTrue(is_new_agent(detected("w1:p1", "codex")))
        self.assertFalse(is_new_agent(detected("w1:p1", "codex", released=True)))
        self.assertFalse(is_new_agent(detected("w1:p1", None)))
        self.assertFalse(is_new_agent({"result": {"type": "subscription_started"}}))


class NamerTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()
        self.h.add(FakePane("w1:p1", "t1", native="opencode"))
        self.h.add(FakePane("w1:p2", "t2"))
        self.h.add(FakePane("w1:p3", "t3", native="claude"))
        self.h.report_agent("w1:p2", SOURCE, "codex", "working", 1)
        self.clock = Clock()
        self.namer = Namer(self.h, DEFAULT_CODES, clock=self.clock)

    def names(self):
        return {x["pane_id"]: x["name"] for x in self.h.list_agents()}

    def test_names_every_unnamed_agent_whatever_registered_it(self):
        with self.assertLogs("asr", logging.INFO) as logs:
            done = self.namer.name_all()
        self.assertEqual(done, [("w1:p1", "opencode", "oc1"), ("w1:p2", "codex", "cx1"),
                                ("w1:p3", "claude", "cc1")])
        self.assertEqual(self.names(), {"w1:p1": "oc1", "w1:p2": "cx1", "w1:p3": "cc1"})
        self.assertIn("callsign: w1:p1 opencode named oc1", "\n".join(logs.output))
        self.assertEqual(self.namer.name_all(), [])                     # nothing left: no renames
        self.assertEqual([c for c in self.h.calls if c[0] == "rename"][3:], [])

    def test_existing_names_are_kept(self):
        self.h.names["w1:p1"] = ("opencode", "reviewer")
        self.h.names["w1:p3"] = ("claude", "oc1")
        self.namer.name_all()
        self.assertEqual(self.names(), {"w1:p1": "reviewer", "w1:p2": "cx1", "w1:p3": "oc1"})

    def test_agent_named_after_the_list_call_is_not_renamed(self):
        real_get = self.h.get_agent

        def get(pane):  # someone (the skill, `agent start`) names it first
            if pane == "w1:p1":
                self.h.names["w1:p1"] = ("opencode", "mine")
            return real_get(pane)

        self.h.get_agent = get
        self.namer.name_all()
        self.assertEqual(self.names()["w1:p1"], "mine")
        self.assertNotIn(("rename", "w1:p1", "oc1"), self.h.calls)

    def test_taken_name_moves_to_the_next_number(self):
        self.h.reserved_names.add("oc1")   # e.g. `agent start oc1` still starting
        self.namer.name_all()
        self.assertEqual(self.names()["w1:p1"], "oc2")

    def test_three_taken_names_defer_that_pane_only(self):
        # Review finding 4: the other panes are still named in the same pass.
        # Every oc<n> the pass offers comes back "taken" (e.g. by names that
        # were pending elsewhere and never showed as live).
        real = self.h.rename_agent

        def rename(target, name):
            if target == "w1:p1":
                self.h.calls.append(("rename", target, name))          # as FakeHerdr records it
                raise HerdrError("agent_name_taken", name)
            return real(target, name)

        self.h.rename_agent = rename
        with self.assertLogs("asr", logging.WARNING):
            self.namer.name_all()
        renames = [c for c in self.h.calls if c[0] == "rename"]
        self.assertEqual(renames, [("rename", "w1:p1", "oc1"), ("rename", "w1:p1", "oc2"),
                                   ("rename", "w1:p1", "oc3"), ("rename", "w1:p2", "cx1"),
                                   ("rename", "w1:p3", "cc1")])
        self.assertEqual(self.namer.deferred, {"w1:p1"})
        self.assertTrue(self.namer.pending())
        self.h.rename_agent = real
        self.namer.name_all()                                            # tried again later
        self.assertEqual(self.names()["w1:p1"], "oc1")                   # taken names were never spent
        self.assertFalse(self.namer.pending())

    def test_last_check_is_right_before_the_rename(self):
        # Review finding 2: the slow presence check runs first, then agent.get.
        order = []
        real_get = self.h.get_agent
        self.h.get_agent = lambda pane: order.append(("get", pane)) or real_get(pane)
        namer = Namer(self.h, {"opencode": "oc"},
                      present=lambda pane, kind: order.append(("present", pane)) or True)
        real_rename = self.h.rename_agent
        self.h.rename_agent = lambda pane, name: order.append(("rename", pane)) or real_rename(pane, name)
        namer.name_all()
        self.assertEqual(order, [("present", "w1:p1"), ("get", "w1:p1"), ("rename", "w1:p1")])

    def test_cooldown_makes_the_namer_pending(self):
        real = self.h.rename_agent

        def rename(target, name):
            if target == "w1:p1":
                raise HerdrError("internal_error", "x")
            return real(target, name)

        self.h.rename_agent = rename
        with self.assertLogs("asr", logging.WARNING):
            self.namer.name_all()
        self.assertTrue(self.namer.pending())
        self.clock.tick(61)
        self.h.rename_agent = real
        self.namer.name_all()
        self.assertFalse(self.namer.pending())

    def test_other_failures_wait_a_minute(self):
        real = self.h.rename_agent
        fail = {"on": True}

        def rename(target, name):
            if target == "w1:p1" and fail["on"]:
                raise HerdrError("internal_error", "x")
            return real(target, name)

        self.h.rename_agent = rename
        with self.assertLogs("asr", logging.WARNING):
            self.namer.name_all()
        self.assertIsNone(self.names()["w1:p1"])
        self.assertEqual(self.names()["w1:p2"], "cx1")                  # the others still get names
        fail["on"] = False
        self.namer.name_all()
        self.assertIsNone(self.names()["w1:p1"])                        # cooling down
        self.clock.tick(61)
        self.namer.name_all()
        self.assertEqual(self.names()["w1:p1"], "oc1")

    def test_agent_gone_before_rename(self):
        real = self.h.rename_agent

        def rename(target, name):
            if target == "w1:p1":
                raise HerdrError("agent_not_found", target)
            return real(target, name)

        self.h.rename_agent = rename
        self.namer.name_all()                                            # no warning, no cooldown
        self.assertEqual(self.namer._cooldown, {})

    def test_no_renames_when_mutations_are_off(self):
        self.namer.can_mutate = lambda: False
        self.assertEqual(self.namer.name_all(), [])
        self.assertNotIn("rename", [c[0] for c in self.h.calls])

    def test_unavailable_propagates(self):
        self.h.down = True
        with self.assertRaises(HerdrUnavailable):
            self.namer.name_all()

    def test_codes_decide_which_kinds_get_names(self):
        Namer(self.h, {"claude": "c"}).name_all()
        self.assertEqual(self.names(), {"w1:p1": None, "w1:p2": None, "w1:p3": "c1"})
        self.assertEqual(Namer(self.h, {}).name_all(), [])

    def test_release_clears_the_name_but_the_number_stays_spent(self):
        self.namer.name_all()
        self.h.release_agent("w1:p2", SOURCE, "codex", 2)
        self.assertNotIn("w1:p2", self.names())
        self.h.report_agent("w1:p2", SOURCE, "codex", "working", 3)
        self.namer.name_all()
        self.assertEqual(self.names()["w1:p2"], "cx2")                 # cx1 is never reused

    def test_monotonic_after_an_agent_exits(self):
        self.namer.name_all()                                          # w1:p2 -> cx1
        self.h.release_agent("w1:p2", SOURCE, "codex", 2)              # the agent exits
        self.assertNotIn("w1:p2", self.names())
        self.h.report_agent("w1:p2", SOURCE, "codex", "working", 3)    # a new one registers
        self.namer.name_all()
        self.assertEqual(self.names()["w1:p2"], "cx2")                 # cx1 is never reused

    def test_preexisting_live_names_raise_the_mark(self):
        self.h.names["w1:p3"] = ("claude", "cc3")                      # named by another tool
        self.namer.name_all()                                          # observes cc3 live
        self.h.names.pop("w1:p3", None)                                # the agent exits
        self.namer.name_all()                                          # w1:p3 is claude again, unnamed
        self.assertEqual(self.names()["w1:p3"], "cc4")

    def test_on_numbers_persists_the_high_water_mark(self):
        saved = []
        namer = Namer(self.h, DEFAULT_CODES, clock=self.clock, on_numbers=saved.append)
        namer.name_all()                                               # one save per rename
        self.assertEqual(saved[-1], {"oc": 1, "cx": 1, "cc": 1})
        self.h.release_agent("w1:p2", SOURCE, "codex", 2)
        self.h.report_agent("w1:p2", SOURCE, "codex", "working", 3)    # unnamed codex again
        real = self.h.rename_agent

        def fail(target, name):
            if target == "w1:p2":
                raise HerdrError("internal_error", "x")
            return real(target, name)

        self.h.rename_agent = fail
        with self.assertLogs("asr", logging.WARNING):
            namer.name_all()                                           # failed rename spends no number
        self.assertEqual(len(saved), 3)
        self.assertEqual(namer.last_numbers.get("cx"), 1)
        self.h.rename_agent = real
        self.clock.tick(61)                                            # out of rename cooldown
        namer.name_all()
        self.assertEqual(saved[-1]["cx"], 2)
        namer2 = Namer(self.h, DEFAULT_CODES, last_numbers=saved[-1])  # restart from the file
        self.h.names.pop("w1:p2", None)                                # w1:p2 unnamed again
        namer2.name_all()
        self.assertEqual(self.names()["w1:p2"], "cx3")                 # continues the high mark


class PhantomTests(unittest.TestCase):
    """After a restart or live handoff Herdr shows an agent in a pane that
    only carries a hook's session record (measured on 0.9.5)."""

    def setUp(self):
        self.h = FakeHerdr()
        # w1:p1: phantom claude (only a shell runs); w1:p2: Claude behind atuin;
        # w1:p3: Claude in the foreground.
        self.h.add(FakePane("w1:p1", "t1", native="claude", shell_pid=100, foreground=[["-zsh"]]))
        self.h.add(FakePane("w1:p2", "t2", native="claude", shell_pid=200,
                            foreground=[["atuin", "pty-proxy", "--shell", "/bin/zsh"]]))
        self.h.add(FakePane("w1:p3", "t3", native="claude", shell_pid=300, foreground=[["claude"]]))
        self.procs = table((100, 1, "-zsh"), (200, 1, "atuin pty-proxy --shell /bin/zsh"),
                           (201, 200, "/bin/zsh -l"), (202, 201, "claude --resume"), (300, 1, "claude"))
        self.snapshots = 0

        def snapshot():
            self.snapshots += 1
            return self.procs

        self.snapshot = snapshot
        self.clock = Clock()
        self.present = agent_process_check(self.h, DEFAULT_PROCESS_NAMES, snapshot)

    def names(self):
        return {x["pane_id"]: x["name"] for x in self.h.list_agents()}

    def test_presence(self):
        self.assertFalse(self.present("w1:p1", "claude"))
        self.assertTrue(self.present("w1:p2", "claude"))           # under the wrapper
        self.assertTrue(self.present("w1:p3", "claude"))           # foreground
        self.assertEqual(self.snapshots, 1)                         # one ps per pass
        self.present.new_pass()
        self.present("w1:p1", "claude")
        self.assertEqual(self.snapshots, 2)

    def test_a_new_pass_sees_an_agent_that_just_started(self):
        # Review finding 1: no snapshot is reused from an earlier pass.
        namer = Namer(self.h, DEFAULT_CODES, present=self.present)
        namer.name_all()
        self.assertIn("w1:p1", namer.phantoms)
        self.procs = table((100, 1, "-zsh"), (101, 100, "claude"), (200, 1, "atuin"), (300, 1, "claude"))
        namer.name_all()                                            # at once, no clock change
        self.assertNotIn("w1:p1", namer.phantoms)
        self.assertEqual(self.names()["w1:p1"], "cc3")

    def test_unknown_when_it_cannot_be_checked(self):
        self.h.process_info_failures = 1
        self.assertIsNone(self.present("w1:p1", "claude"))
        self.procs = None                                           # ps failed
        self.assertIsNone(self.present("w1:p1", "claude"))
        self.assertTrue(self.present("w1:p3", "claude"))           # the foreground needs no ps
        self.procs = table((100, 1, "-zsh"))
        self.assertFalse(self.present("w1:p1", "claude"))          # a failed ps is not kept

    def test_kind_without_process_names_uses_its_own_name(self):
        self.h.add(FakePane("w1:p4", "t4", native="pi", shell_pid=400, foreground=[["pi"]]))
        self.assertTrue(self.present("w1:p4", "pi"))

    def test_phantom_is_not_named_and_does_not_take_a_number(self):
        namer = Namer(self.h, DEFAULT_CODES, present=self.present)
        with self.assertLogs("asr", logging.INFO) as logs:
            namer.name_all()
        self.assertEqual(self.names(), {"w1:p1": None, "w1:p2": "cc1", "w1:p3": "cc2"})
        self.assertIn("w1:p1 claude not named: no claude process", "\n".join(logs.output))
        self.assertEqual(namer.phantoms, {"w1:p1": "claude"})
        with self.assertNoLogs("asr", logging.INFO) if hasattr(self, "assertNoLogs") else _quiet():
            namer.name_all()                                        # logged once, not on every pass

    def test_phantom_that_becomes_real_is_named(self):
        namer = Namer(self.h, DEFAULT_CODES, present=self.present)
        namer.name_all()
        self.procs = table((100, 1, "-zsh"), (101, 100, "claude"), (200, 1, "atuin"), (300, 1, "claude"))
        namer.name_all()
        self.assertEqual(self.names()["w1:p1"], "cc3")
        self.assertEqual(namer.phantoms, {})

    def test_closed_phantom_pane_is_forgotten(self):
        namer = Namer(self.h, DEFAULT_CODES, present=self.present)
        namer.name_all()
        del self.h.panes["w1:p1"]
        namer.name_all()
        self.assertEqual(namer.phantoms, {})

    def test_failed_check_does_not_block_the_name(self):
        namer = Namer(self.h, DEFAULT_CODES, present=lambda pane, kind: None)
        namer.name_all()
        self.assertEqual(self.names()["w1:p1"], "cc1")

    def test_watcher_rechecks_phantoms_while_idle(self):
        namer = Namer(self.h, DEFAULT_CODES, present=self.present)
        passes = []
        real = namer.name_all
        namer.name_all = lambda: passes.append(self.clock()) or real()
        ticks = {"n": 0}

        def stop():  # each idle stream read: one second passes
            ticks["n"] += 1
            self.clock.tick(1)
            return ticks["n"] > 70

        CallsignWatch(namer, self.h, stop=stop, sleep=lambda s: None, clock=self.clock,
                      recheck_s=30).run()
        self.assertEqual(len(passes), 3)                            # on subscribe, then every 30 s
        self.assertGreaterEqual(passes[1] - passes[0], 30)

    def test_watcher_retries_an_expired_cooldown_while_idle(self):
        # Review finding 4: a cooldown expires without any event.
        del self.h.panes["w1:p1"]
        namer = Namer(self.h, DEFAULT_CODES, present=self.present, clock=self.clock)
        real = self.h.rename_agent
        fail = {"on": True}

        def rename(target, name):
            if fail["on"]:
                raise HerdrError("internal_error", "x")
            return real(target, name)

        self.h.rename_agent = rename
        ticks = {"n": 0}

        def stop():
            ticks["n"] += 1
            self.clock.tick(1)
            if ticks["n"] == 5:
                fail["on"] = False                                   # the server recovers
            return ticks["n"] > 100

        with self.assertLogs("asr", logging.WARNING):
            CallsignWatch(namer, self.h, stop=stop, sleep=lambda s: None, clock=self.clock, recheck_s=30).run()
        self.assertEqual(self.names(), {"w1:p2": "cc1", "w1:p3": "cc2"})

    def test_no_idle_passes_without_phantoms(self):
        del self.h.panes["w1:p1"]
        namer = Namer(self.h, DEFAULT_CODES, present=self.present)
        passes = []
        real = namer.name_all
        namer.name_all = lambda: passes.append(1) or real()
        ticks = {"n": 0}

        def stop():
            ticks["n"] += 1
            self.clock.tick(1)
            return ticks["n"] > 70

        CallsignWatch(namer, self.h, stop=stop, sleep=lambda s: None, clock=self.clock).run()
        self.assertEqual(len(passes), 1)


class _quiet:
    """assertNoLogs is Python 3.10+; on 3.9 just run the block."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.h = FakeHerdr()
        self.h.add(FakePane("w1:p1", "t1", native="opencode"))
        self.namer = Namer(self.h, DEFAULT_CODES)
        self.sleeps = []

    def watch(self, stop):
        return CallsignWatch(self.namer, self.h, stop=stop, sleep=self.sleeps.append)

    def stop_when_events_drained(self, extra=0):
        left = {"n": extra}

        def stop():
            if self.h.events:
                return False
            left["n"] -= 1
            return left["n"] < 0

        return stop

    def counting(self):
        passes = []
        real = self.namer.name_all

        def name_all():
            passes.append(sorted(x["pane_id"] for x in self.h.list_agents()))
            return real()

        self.namer.name_all = name_all
        return passes

    def test_names_existing_agents_on_subscribe_then_new_ones_on_events(self):
        passes = self.counting()

        def add_agent():  # the agent appears just before its event arrives
            self.assertIsNone(self.h._agent("w1:p2"))
            self.h.add(FakePane("w1:p2", "t2", native="codex"))
            return detected("w1:p2", "codex")

        self.h.events = [add_agent, detected("w1:p2", "codex", released=True)]
        self.watch(self.stop_when_events_drained(extra=2)).run()
        self.assertIn(("subscribe", ("pane.agent_detected",)), self.h.calls)
        self.assertEqual({x["pane_id"]: x["name"] for x in self.h.list_agents()}, {"w1:p1": "oc1", "w1:p2": "cx1"})
        # One pass on subscribe (w1:p1 only), one for the new agent, none for the release.
        self.assertEqual(passes, [["w1:p1"], ["w1:p1", "w1:p2"]])

    def test_resubscribes_after_the_stream_closes(self):
        self.h.events = ["CLOSE", detected("w1:p1", "opencode")]
        self.watch(self.stop_when_events_drained(extra=2)).run()
        subs = [c for c in self.h.calls if c[0] == "subscribe"]
        self.assertEqual(len(subs), 2)
        self.assertTrue(self.sleeps)                                      # waited before resubscribing

    def test_backs_off_while_the_server_is_down(self):
        self.h.down = True
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 200

        self.watch(stop).run()
        self.assertGreaterEqual(max(self.sleeps), 0.1)
        self.assertNotIn("subscribe", [c[0] for c in self.h.calls])

    def test_falls_back_to_polling_when_subscriptions_are_refused(self):
        self.h.subscribe_error = HerdrError("unknown_method", "no events")
        calls = {"n": 0}

        def stop():
            calls["n"] += 1
            return calls["n"] > 3

        with self.assertLogs("asr", logging.WARNING):
            self.watch(stop).run()
        self.assertEqual({x["pane_id"]: x["name"] for x in self.h.list_agents()}, {"w1:p1": "oc1"})

    def test_a_crash_is_logged_not_raised(self):
        self.h.subscribe = None  # TypeError when called
        with self.assertLogs("asr", logging.ERROR):
            self.watch(lambda: False).run()

    def test_stops_at_once(self):
        self.watch(lambda: True).run()
        self.assertEqual(self.h.calls, [])


class ConfigTests(unittest.TestCase):
    def test_defaults(self):
        cfg = from_mapping({})
        self.assertTrue(cfg.callsigns)
        self.assertEqual(cfg.callsign_codes, DEFAULT_CODES)

    def test_off_and_codes(self):
        cfg = from_mapping({"callsigns": False, "callsign_codes": {"claude": "c", "pi": "pi", "grok": "",
                                                                    "antigravity": "anti"}})
        self.assertFalse(cfg.callsigns)
        self.assertEqual(cfg.callsign_codes, {"opencode": "oc", "codex": "cx", "claude": "c", "agy": "anti",
                                              "pi": "pi"})
        self.assertEqual(cfg.warnings, [])

    def test_process_names_for_any_kind(self):
        # Review finding 3: a custom callsign kind can name its executable.
        cfg = from_mapping({"callsign_codes": {"gemini": "gm"},
                            "process_names": {"gemini": ["gemini-cli"], "antigravity-cli": ["agy2"],
                                              "Bad Kind": ["x"]}})
        self.assertEqual(cfg.process_names["gemini"], ("gemini-cli",))
        self.assertEqual(cfg.process_names["agy"], ("agy2",))
        self.assertEqual(len(cfg.warnings), 1)
        self.assertEqual(parse_codes({"antigravity-cli": "an"}, []).get("agy"), "an")

    def test_invalid_codes_are_ignored_with_a_warning(self):
        w = []
        codes = parse_codes({"claude": "C1", "codex": 3, "Bad Kind": "x", "opencode": "o" * 29}, w)
        self.assertEqual(codes, DEFAULT_CODES)
        self.assertEqual(len(w), 4)
        w = []
        self.assertEqual(parse_codes(["oc"], w), DEFAULT_CODES)
        self.assertEqual(len(w), 1)


if __name__ == "__main__":
    unittest.main()
