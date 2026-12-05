import logging
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.fakes import Clock, FakeHerdr

from agent_screen_reporter import lifecycle
from agent_screen_reporter.config import Config
from agent_screen_reporter.engine import StopRequested
from agent_screen_reporter.herdr import HerdrUnavailable
from agent_screen_reporter.lifecycle import FileLock, ParentWatch, Paths, StopFlag, lock_is_held

SERVER = 4000      # pid of the Herdr server in these tests
REPORTER = 4242    # pid of an existing reporter


class FakeInspector:
    def __init__(self):
        self.procs = {}  # pid -> {"ppid":, "args":, "start":}

    def add(self, pid, ppid, args="python3 -m agent_screen_reporter run", start="Thu Nov 26 18:00:00 2026"):
        self.procs[pid] = {"ppid": ppid, "args": args, "start": start}

    def alive(self, pid):
        return pid in self.procs

    def ppid(self, pid):
        return self.procs.get(pid, {}).get("ppid")

    def start_time(self, pid):
        return self.procs.get(pid, {}).get("start")

    def args(self, pid):
        return self.procs.get(pid, {}).get("args", "")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="asr-test-")
        self.paths = Paths(self.dir, "testkey")
        self.paths.ensure()
        self.h = FakeHerdr()
        self.cfg = Config()
        self.cfg.startup_timeout_s = 5
        self.out = []
        self.holders = []
        self.insp = FakeInspector()
        self.insp.add(SERVER, 1, args="herdr server")

    def tearDown(self):
        for lock in self.holders:
            lock.release()
        logging.getLogger("asr").handlers[:] = []
        shutil.rmtree(self.dir, ignore_errors=True)

    def existing_reporter(self, pid=REPORTER, parent=SERVER, current_parent=None, **proc):
        """A reporter process holding the server lock."""
        lock = FileLock(self.paths.reporter_lock)
        self.assertTrue(lock.acquire())
        self.holders.append(lock)
        self.insp.add(pid, parent if current_parent is None else current_parent, **proc)
        lifecycle.write_json(self.paths.reporter_json, {
            "pid": pid, "parent_pid": parent, "start_time": "Thu Nov 26 18:00:00 2026"})
        return lock

    def acquire(self, **kw):
        clock = kw.pop("clock", None) or Clock()
        return lifecycle.acquire_reporter_lock(self.paths, self.out.append, self.insp,
                                               sleep=kw.pop("sleep", clock.tick), clock=clock, **kw)


class LockTests(Base):
    def test_lock_is_exclusive_and_dropped_on_release(self):
        a = FileLock(self.paths.reporter_lock)
        b = FileLock(self.paths.reporter_lock)
        self.assertTrue(a.acquire())
        self.assertTrue(lock_is_held(self.paths.reporter_lock))
        self.assertFalse(b.acquire())
        a.release()
        self.assertFalse(lock_is_held(self.paths.reporter_lock))
        self.assertTrue(b.acquire())
        b.release()

    def test_paths_are_per_server(self):
        env = {"HERDR_PLUGIN_STATE_DIR": self.dir}
        a = Paths.for_server("/tmp/a/herdr.sock", env)
        b = Paths.for_server("/tmp/b/herdr.sock", env)
        self.assertNotEqual(a.reporter_lock, b.reporter_lock)
        self.assertEqual(a.state_dir, self.dir)


class ExistingReporterTests(Base):
    def test_first_reporter_gets_the_lock(self):
        lock = self.acquire()
        self.assertIsNotNone(lock)
        lock.release()

    def test_healthy_reporter_makes_new_one_exit(self):
        self.existing_reporter()
        self.assertIsNone(self.acquire())
        self.assertIn("already running (pid 4242)", self.out[-1])

    def test_repeated_starts_all_exit(self):
        self.existing_reporter()
        for _ in range(3):
            self.assertIsNone(self.acquire())
        self.assertEqual(len(self.out), 3)

    def test_takes_over_from_orphan_after_it_exits(self):
        lock = self.existing_reporter(current_parent=1)  # its server was handed off
        clock = Clock()

        def tick(seconds):
            clock.tick(seconds)
            if clock.now > 1001:  # the orphan's watchdog fires
                lock.release()

        new = self.acquire(clock=clock, sleep=tick)
        self.assertIsNotNone(new)
        new.release()
        self.assertIn("belongs to a previous server", self.out[0])

    def test_handoff_race_old_server_still_alive(self):
        # Seen on a live 0.9.5 handoff: the new server (5000) runs startup
        # while the old server (4000) and its reporter are still alive.
        lock = self.existing_reporter(parent=SERVER)
        self.insp.add(5000, 1, args="herdr server --handoff-import")
        clock = Clock()

        def tick(seconds):
            clock.tick(seconds)
            if clock.now > 1001:  # old server exits; its reporter's watchdog fires
                lock.release()

        new = self.acquire(clock=clock, sleep=tick, my_server=5000)
        self.assertIsNotNone(new)
        new.release()

    def test_same_server_start_action_exits(self):
        self.existing_reporter(parent=SERVER)
        self.assertIsNone(self.acquire(my_server=SERVER))

    def test_manual_run_never_displaces_a_healthy_reporter(self):
        self.existing_reporter(parent=SERVER)
        sent = []
        self.assertIsNone(self.acquire(my_server=None, kill=lambda pid, sig: sent.append(pid)))
        self.assertEqual(sent, [])

    def test_ends_stuck_orphan_and_takes_over(self):
        lock = self.existing_reporter(current_parent=1)
        sent = []

        def kill(pid, sig):
            sent.append((pid, sig))
            if sig == signal.SIGKILL:
                lock.release()

        new = self.acquire(kill=kill, wait_s=1)
        self.assertIsNotNone(new)
        new.release()
        # SIGUSR1 = "exit quietly" (no releases, owned file kept); SIGTERM is only for `stop`.
        self.assertEqual(sent, [(REPORTER, signal.SIGUSR1), (REPORTER, signal.SIGKILL)])

    def test_unverifiable_holder_is_left_alone(self):
        # The pid in the record now belongs to another program.
        self.existing_reporter(args="/usr/bin/vim notes.txt")
        sent = []
        self.assertIsNone(self.acquire(kill=lambda pid, sig: sent.append(pid), wait_s=1))
        self.assertEqual(sent, [])

    def test_reused_pid_with_other_start_time_is_not_a_reporter(self):
        self.existing_reporter(current_parent=1, start="Fri Nov 27 09:00:00 2026")
        sent = []
        self.assertIsNone(self.acquire(kill=lambda pid, sig: sent.append(pid), wait_s=1))
        self.assertEqual(sent, [])

    def test_concurrent_starts_leave_one_reporter(self):
        winners = []
        barrier = threading.Barrier(4)

        def start():
            barrier.wait()
            lock = FileLock(self.paths.reporter_lock)
            if lock.acquire():
                winners.append(lock)

        threads = [threading.Thread(target=start) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(len(winners), 1)
        winners[0].release()


class ParentWatchTests(unittest.TestCase):
    def test_detects_parent_change_and_exits_without_waiting_for_main(self):
        parents = iter([100] + [100] * 2 + [1] * 50)
        stopped, exited = [], []
        watch = ParentWatch(on_orphan=lambda: stopped.append(True), interval=0.01,
                            getppid=lambda: next(parents), hard_exit=exited.append, grace=0.01)
        self.assertEqual(watch.parent, 100)
        watch.start()
        watch.join(2)
        self.assertEqual(stopped, [True])
        self.assertEqual(exited, [0])


class RunLoopTests(Base):
    def test_reconnects_after_server_outage(self):
        engine = mock.Mock()
        engine.poll.side_effect = [None, HerdrUnavailable("down"), HerdrUnavailable("down"), None, None]
        sleeps = []
        reason = lifecycle.run_loop(engine, self.cfg, StopFlag(), sleep=sleeps.append, max_polls=5)
        self.assertEqual(reason, "max polls")
        self.assertEqual(engine.poll.call_count, 5)
        self.assertGreater(sum(sleeps), 2.5)  # backed off 1 s, then 2 s

    def test_gives_up_when_server_stays_unreachable(self):
        engine = mock.Mock()
        engine.poll.side_effect = HerdrUnavailable("down")
        clock = Clock()
        reason = lifecycle.run_loop(engine, self.cfg, StopFlag(), sleep=clock.tick, clock=clock, max_down_s=30)
        self.assertEqual(reason, "server unreachable")

    def test_stop_requested_mid_poll_ends_loop(self):
        engine = mock.Mock()
        stop = StopFlag()

        def poll():
            stop.set("SIGTERM")
            raise StopRequested()

        engine.poll.side_effect = poll
        self.assertEqual(lifecycle.run_loop(engine, self.cfg, stop, sleep=lambda s: None), "SIGTERM")
        self.assertEqual(engine.poll.call_count, 1)

    def test_sighup_budget_is_short_sigterm_is_not(self):
        hup, term = StopFlag(), StopFlag()
        hup.set("SIGHUP")
        term.set("SIGTERM")
        self.assertLessEqual(hup.release_budget(), 0.4)
        self.assertEqual(term.release_budget(), 2.0)


class RunTests(Base):
    def test_duplicate_exits_before_running(self):
        self.existing_reporter()
        env = {"HERDR_PLUGIN_ID": lifecycle.PLUGIN_ID}  # launched by the same server
        with mock.patch.object(lifecycle, "Engine") as engine_cls, \
                mock.patch.object(lifecycle.os, "getppid", return_value=SERVER):
            rc = lifecycle.run(self.cfg, self.h, self.paths, out=self.out.append, inspector=self.insp, env=env)
        self.assertEqual(rc, 0)
        engine_cls.assert_not_called()
        self.assertIn("already running", self.out[-1])

    def test_refuses_without_a_parent_to_follow(self):
        with mock.patch.object(lifecycle.os, "getppid", return_value=1):
            self.assertEqual(lifecycle.run(self.cfg, self.h, self.paths, out=self.out.append), 2)

    def test_exits_when_api_never_answers(self):
        self.h.ping_failures = 10**6
        self.cfg.startup_timeout_s = 0
        with mock.patch.object(lifecycle.time, "sleep"):
            self.assertEqual(lifecycle.run(self.cfg, self.h, self.paths, out=self.out.append), 1)

    def test_waits_for_api_readiness(self):
        self.h.ping_failures = 3
        clock = Clock()
        self.assertTrue(lifecycle.wait_for_api(self.h, 5, sleep=clock.tick, clock=clock))


class StopStatusTests(Base):
    def test_stop_signals_verified_reporter(self):
        lock = self.existing_reporter()
        sent = []

        def kill(pid, sig):
            sent.append((pid, sig))
            lock.release()  # it releases its registrations and exits

        rc = lifecycle.stop(self.h, self.paths, out=self.out.append, sleep=lambda s: None,
                            wait_s=1, kill=kill, inspector=self.insp)
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [(REPORTER, signal.SIGTERM)])

    def test_stop_never_signals_an_unverified_pid(self):
        self.existing_reporter(args="/usr/bin/vim notes.txt")
        sent = []
        rc = lifecycle.stop(self.h, self.paths, out=self.out.append, sleep=lambda s: None, wait_s=0.1,
                            kill=lambda pid, sig: sent.append(pid), inspector=self.insp)
        self.assertEqual(rc, 1)
        self.assertEqual(sent, [])

    def test_stop_never_signals_a_reused_pid(self):
        self.existing_reporter(start="Fri Nov 27 09:00:00 2026")
        sent = []
        lifecycle.stop(self.h, self.paths, out=self.out.append, sleep=lambda s: None, wait_s=0.1,
                       kill=lambda pid, sig: sent.append(pid), inspector=self.insp)
        self.assertEqual(sent, [])

    def test_stop_kills_unresponsive_reporter_and_cleans_up(self):
        from tests.fakes import FakePane
        lock = self.existing_reporter()
        self.h.add(FakePane("w1:p1", "t1"))
        self.h.report_agent("w1:p1", lifecycle.SOURCE, "opencode", "working", 0)
        lifecycle.write_json(self.paths.owned_json, {"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        sent = []

        def kill(pid, sig):
            sent.append(sig)
            if sig == signal.SIGKILL:
                lock.release()

        rc = lifecycle.stop(self.h, self.paths, out=self.out.append, sleep=lambda s: None, wait_s=0.1,
                            kill=kill, inspector=self.insp)
        self.assertEqual(rc, 0)
        self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])
        self.assertNotIn("w1:p1", self.h.regs)
        self.assertEqual(lifecycle.read_json(self.paths.owned_json), {})

    def test_stop_when_not_running(self):
        self.assertEqual(lifecycle.stop(self.h, self.paths, out=self.out.append, inspector=self.insp), 0)
        self.assertIn("not running", self.out[-1])

    def test_status_lists_owned_and_orphan_state(self):
        self.existing_reporter(current_parent=1)
        lifecycle.write_json(self.paths.owned_json, {"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        lifecycle.status(self.cfg, self.h, self.paths, out=self.out.append, inspector=self.insp)
        text = "\n".join(self.out)
        self.assertIn("running headless (pid 4242, parent 4000) - ORPHANED", text)
        self.assertIn("w1:p1: opencode working", text)



class ReviewRegressionTests(Base):
    """Lifecycle findings of the agy review (round 1)."""

    def test_3_quiet_exit_flag(self):
        flag = StopFlag()
        flag.set("SIGUSR1")
        self.assertTrue(flag.quiet)
        term = StopFlag()
        term.set("SIGTERM")
        self.assertFalse(term.quiet)

    def test_4_watch_uses_the_parent_from_process_start(self):
        watch = ParentWatch(on_orphan=lambda: None, parent=SERVER, getppid=lambda: 1)
        self.assertTrue(watch.orphaned())             # orphaned before the watch started

    def test_4_run_exits_when_orphaned_while_waiting_for_the_lock(self):
        ppids = iter([SERVER, SERVER, 1, 1, 1, 1])
        with mock.patch.object(lifecycle.os, "getppid", side_effect=lambda: next(ppids)), \
                mock.patch.object(lifecycle, "Engine") as engine_cls:
            rc = lifecycle.run(self.cfg, self.h, self.paths, out=self.out.append, inspector=self.insp,
                               env={"HERDR_PLUGIN_ID": lifecycle.PLUGIN_ID})
        self.assertEqual(rc, 1)
        engine_cls.assert_not_called()
        self.assertFalse(lock_is_held(self.paths.reporter_lock))
        self.assertEqual(lifecycle.read_json(self.paths.reporter_json), {})

    def test_6_lock_check_creates_nothing(self):
        missing = Paths(os.path.join(self.dir, "not-yet"), "k")
        self.assertFalse(lock_is_held(missing.reporter_lock))
        self.assertFalse(os.path.exists(missing.state_dir))
        self.assertFalse(lock_is_held(self.paths.reporter_lock))
        self.assertFalse(os.path.exists(self.paths.reporter_lock))
        lifecycle.status(self.cfg, self.h, missing, out=self.out.append, inspector=self.insp)
        self.assertIn("not running", "\n".join(self.out))

    def test_8_output_is_flushed_before_detaching(self):
        order = []
        out, err = mock.Mock(), mock.Mock()
        out.flush.side_effect = lambda: order.append("flush-out")
        err.flush.side_effect = lambda: order.append("flush-err")
        with mock.patch.object(lifecycle.sys, "stdout", out), mock.patch.object(lifecycle.sys, "stderr", err), \
                mock.patch.object(lifecycle.os, "open", return_value=99), \
                mock.patch.object(lifecycle.os, "dup2", side_effect=lambda a, b: order.append(f"dup2-{b}")), \
                mock.patch.object(lifecycle.os, "close"):
            lifecycle._detach_output()
        self.assertEqual(order, ["flush-out", "flush-err", "dup2-1", "dup2-2"])

    def test_11_1_seq_file_round_trip(self):
        self.assertEqual(lifecycle.load_seq(self.paths), 0)
        lifecycle.save_seq(self.paths, 1234)
        self.assertEqual(lifecycle.load_seq(self.paths), 1234)

    def test_11_2_stop_without_reporter_releases_crash_leftovers(self):
        from tests.fakes import FakePane
        self.h.add(FakePane("w1:p1", "t1"))
        self.h.report_agent("w1:p1", lifecycle.SOURCE, "opencode", "working", 0)
        lifecycle.write_json(self.paths.owned_json, {"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        rc = lifecycle.stop(self.h, self.paths, out=self.out.append, inspector=self.insp)
        self.assertEqual(rc, 0)
        self.assertNotIn("w1:p1", self.h.regs)
        self.assertEqual(lifecycle.read_json(self.paths.owned_json), {})

    def test_11_3_unreachable_leftovers_are_kept(self):
        lifecycle.write_json(self.paths.owned_json, {"t1": {"pane_id": "w1:p1", "kind": "opencode", "state": "working"}})
        self.h.down = True
        lifecycle.release_leftovers(self.h, self.paths, self.out.append)
        self.assertEqual(list(lifecycle.read_json(self.paths.owned_json)), ["t1"])
        self.assertIn("kept", self.out[-1])

    def test_15_ps_runs_untruncated_in_the_c_locale(self):
        calls = []

        def fake_run(args, **kw):
            calls.append((args, kw.get("env", {}).get("LC_ALL")))
            return mock.Mock(returncode=0, stdout=b"Thu Nov 26 18:00:00 2026\n")

        with mock.patch.object(lifecycle.subprocess, "run", side_effect=fake_run):
            lifecycle.ProcInspector().start_time(123)
        self.assertIn("-ww", calls[0][0])
        self.assertEqual(calls[0][1], "C")

class CallsignLifecycleTests(Base):
    def test_watcher_starts_only_when_on(self):
        from tests.fakes import FakePane
        self.cfg.callsigns = False
        self.assertIsNone(lifecycle.start_callsigns(self.cfg, self.h, stop=lambda: True, can_mutate=lambda: True))
        self.cfg.callsigns = True
        self.cfg.callsign_codes = {}
        self.assertIsNone(lifecycle.start_callsigns(self.cfg, self.h, stop=lambda: True, can_mutate=lambda: True))
        self.cfg.callsign_codes = {"opencode": "oc"}
        self.h.add(FakePane("w1:p1", "t1", native="opencode"))
        done = threading.Event()

        def stop():  # run until the first pass has named the agent
            if any(c[0] == "rename" for c in self.h.calls):
                done.set()
            return done.is_set()

        watcher = lifecycle.start_callsigns(self.cfg, self.h, stop=stop, can_mutate=lambda: True)
        self.assertIsNotNone(watcher)
        watcher.join(5)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(self.h.list_agents()[0]["name"], "oc1")

    def test_callsign_numbers_round_trip(self):
        self.assertEqual(lifecycle.load_callsign_numbers(self.paths), {})
        lifecycle.save_callsign_numbers(self.paths, {"oc": 3, "cc": 1})
        self.assertEqual(lifecycle.load_callsign_numbers(self.paths), {"oc": 3, "cc": 1})

    def test_callsign_numbers_ignore_bad_entries(self):
        self.assertEqual(lifecycle.load_callsign_numbers(self.paths), {})
        with open(self.paths.callsigns_json, "w", encoding="utf-8") as fh:
            fh.write('{"last_numbers": {"oc": 4, "x": "two", "b": true, "z": 0}}')
        self.assertEqual(lifecycle.load_callsign_numbers(self.paths), {"oc": 4})
        lifecycle.write_json(self.paths.callsigns_json, {"last_numbers": "not-a-dict"})
        self.assertEqual(lifecycle.load_callsign_numbers(self.paths), {})

    def test_start_callsigns_loads_and_saves_numbers(self):
        from tests.fakes import FakePane
        lifecycle.save_callsign_numbers(self.paths, {"oc": 2})
        self.h.add(FakePane("w1:p1", "t1", native="opencode"))
        done = threading.Event()

        def stop():
            return done.is_set()

        watcher = lifecycle.start_callsigns(self.cfg, self.h, stop=stop, can_mutate=lambda: True,
                                            paths=self.paths)
        self.assertIsNotNone(watcher)
        deadline = time.time() + 5
        while self.h.list_agents()[0]["name"] is None and time.time() < deadline:
            time.sleep(0.01)
        done.set()
        watcher.join(5)
        self.assertFalse(watcher.is_alive())
        self.assertEqual(self.h.list_agents()[0]["name"], "oc3")
        self.assertEqual(lifecycle.load_callsign_numbers(self.paths)["oc"], 3)

    def test_save_callsign_numbers_warns_and_naming_continues(self):
        from agent_screen_reporter.callsign import Namer, DEFAULT_CODES
        from tests.fakes import FakePane
        self.h.add(FakePane("w1:p1", "t1", native="opencode"))
        with mock.patch.object(lifecycle, "write_json", side_effect=OSError("disk full")):
            with self.assertLogs("asr", logging.WARNING):
                lifecycle.save_callsign_numbers(self.paths, {"oc": 3})   # warns, does not raise
            namer = Namer(self.h, DEFAULT_CODES,
                          on_numbers=lambda nums: lifecycle.save_callsign_numbers(self.paths, nums))
            with self.assertLogs("asr", logging.WARNING):
                namer.name_all()                                         # saving fails per rename
        self.assertEqual(self.h.list_agents()[0]["name"], "oc1")         # naming still worked
        self.assertEqual(namer.last_numbers, {"oc": 1})

    def test_scan_uses_persisted_numbers_without_writing(self):
        from tests.fakes import FakePane
        self.h.add(FakePane("w1:p1", "t1", native="claude"))
        lifecycle.save_callsign_numbers(self.paths, {"cc": 5})
        before = lifecycle.read_json(self.paths.callsigns_json)
        lifecycle.scan(self.cfg, self.h, out=self.out.append, paths=self.paths)
        self.assertIn("  w1:p1        claude    -> cc6", self.out)
        self.assertEqual(lifecycle.read_json(self.paths.callsigns_json), before)

    def test_run_waits_for_the_callsign_thread_before_freeing_the_lock(self):
        # Review finding 7: no rename may still be in flight when a successor
        # starts; releases come first (SIGHUP leaves about 0.4 s for them).
        order = []
        watcher = mock.Mock()
        watcher.join.side_effect = lambda timeout: order.append(("join", timeout))
        engine = mock.Mock()
        engine.shutdown.side_effect = lambda **kw: order.append("shutdown") or 0
        server_lock = mock.Mock()
        server_lock.release.side_effect = lambda: order.append("unlock")
        with mock.patch.object(lifecycle.os, "getppid", return_value=SERVER), \
                mock.patch.object(lifecycle, "acquire_reporter_lock", return_value=server_lock), \
                mock.patch.object(lifecycle, "Engine", return_value=engine), \
                mock.patch.object(lifecycle, "run_loop", return_value="stopped"), \
                mock.patch.object(lifecycle, "start_callsigns", return_value=watcher), \
                mock.patch.object(lifecycle, "install_signal_handlers"), \
                mock.patch.object(lifecycle, "_detach_output"), \
                mock.patch.object(lifecycle, "setup_logging"), \
                mock.patch.object(lifecycle, "ParentWatch") as parent_watch:
            parent_watch.return_value.orphaned.return_value = False
            rc = lifecycle.run(self.cfg, self.h, self.paths, out=self.out.append, inspector=self.insp, env={})
        self.assertEqual(rc, 0)
        self.assertEqual(order, ["shutdown", ("join", lifecycle.CALLSIGN_JOIN_S), "unlock"])

    def test_status_shows_callsigns(self):
        lifecycle.status(self.cfg, self.h, self.paths, out=self.out.append, inspector=self.insp)
        self.assertIn("callsigns     : on (agy ag, claude cc, codex cx, grok gk, opencode oc)", self.out)
        self.cfg.callsigns = False
        self.out.clear()
        lifecycle.status(self.cfg, self.h, self.paths, out=self.out.append, inspector=self.insp)
        self.assertIn("callsigns     : off", self.out)

    def test_scan_shows_phantoms(self):
        from tests.fakes import FakePane, table
        self.h.add(FakePane("w1:p1", "t1", native="claude", shell_pid=100, foreground=[["-zsh"]]))
        self.h.add(FakePane("w1:p2", "t2", native="claude", shell_pid=200, foreground=[["claude"]]))
        with mock.patch.object(lifecycle.procs, "snapshot", return_value=table((100, 1, "-zsh"))):
            lifecycle.scan(self.cfg, self.h, out=self.out.append)
        self.assertIn("  w1:p2        claude    -> cc1", self.out)
        self.assertIn("  w1:p1        claude    skipped: no claude process in the pane (phantom)", self.out)

    def test_scan_lists_callsigns_without_renaming(self):
        from tests.fakes import FakePane
        self.h.add(FakePane("w1:p1", "t1", native="claude"))
        lifecycle.scan(self.cfg, self.h, out=self.out.append)
        self.assertIn("  w1:p1        claude    -> cc1", self.out)
        self.assertNotIn("rename", [c[0] for c in self.h.calls])


if __name__ == "__main__":
    unittest.main()
