import unittest
from unittest import mock

from tests.fakes import ROOT  # noqa: F401  (sys.path)
from agent_screen_reporter import procs
from agent_screen_reporter.procs import Proc, ProcessTable, parse_ps


class ProcsTests(unittest.TestCase):
    def test_parse_ps_skips_malformed_lines(self):
        out = "  1     0 /sbin/launchd\n 10     1 atuin pty-proxy --shell /bin/zsh\nbad line\n 11 10\n"
        got = parse_ps(out)
        self.assertEqual([(p.pid, p.ppid, list(p.argv)) for p in got],
                         [(1, 0, ["/sbin/launchd"]), (10, 1, ["atuin", "pty-proxy", "--shell", "/bin/zsh"]),
                          (11, 10, [])])

    def test_descendants_survive_cycles_and_respect_depth(self):
        cyc = ProcessTable([Proc(5, 6, ["a"]), Proc(6, 5, ["b"])])
        self.assertEqual(sorted(p.pid for p in cyc.descendants([5])), [5, 6])
        chain = ProcessTable([Proc(i, i - 1, ["x"]) for i in range(1, 30)])
        self.assertEqual(len(chain.descendants([1], max_depth=3)), 4)

    def test_find_matches_agent_under_wrapper(self):
        t = ProcessTable([Proc(10, 1, ["atuin"]), Proc(11, 10, ["/bin/zsh"]), Proc(12, 11, ["opencode"])])
        self.assertEqual(t.find([10], ["opencode"]).pid, 12)
        self.assertIsNone(t.find([10], ["codex"]))

    def test_snapshot_uses_ww_and_c_locale(self):
        seen = {}

        def run(args, **kw):
            seen["args"], seen["lc"] = args, kw["env"].get("LC_ALL")
            return mock.Mock(returncode=0, stdout=b" 1 0 launchd\n")

        table = procs.snapshot(run=run)
        self.assertIn("-ww", seen["args"])
        self.assertEqual(seen["lc"], "C")
        self.assertIn(1, table.by_pid)

    def test_snapshot_failure_is_none(self):
        self.assertIsNone(procs.snapshot(run=mock.Mock(side_effect=OSError("no ps"))))


if __name__ == "__main__":
    unittest.main()
