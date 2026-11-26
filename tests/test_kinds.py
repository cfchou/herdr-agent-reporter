import unittest

import tests.fakes  # noqa: F401  (sys.path)
from agent_screen_reporter.kinds import match_label, match_title, process_matches, resolve_kind


class TitleTests(unittest.TestCase):
    def test_agent_written_titles(self):
        cases = {
            "OC | gz-worklog project": "opencode",
            "opencode": "opencode",
            "✳ Fix the flaky test": "claude",
            "◑ Agent Screen Reporter Herdr plugin": "claude",
            "Claude Code": "claude",
            "grok": "grok",
            "refactor parser - grok": "grok",
            "⠧ grok": "grok",
            "codex": "codex",
            "agy": "agy",
            "antigravity": "agy",
        }
        for title, kind in cases.items():
            with self.subTest(title=title):
                self.assertEqual(match_title(title), kind)

    def test_conservative_non_matches(self):
        for title in [
            "chifeng@Mac:/Users/chifeng/project",
            "vim claude.md",
            "⠋ Working on it",            # spinner alone is shared by several agents
            "codexplorer",
            "grokking algorithms",
            "OC|no space",
            "notes about opencode",
            "",
            None,
        ]:
            with self.subTest(title=title):
                self.assertIsNone(match_title(title))

    def test_labels(self):
        self.assertEqual(match_label("atuin › OC | gz-worklog project"), "opencode")
        self.assertEqual(match_label("claude"), "claude")
        self.assertEqual(match_label("Codex: review"), "codex")
        self.assertEqual(match_label("antigravity #2"), "agy")
        self.assertIsNone(match_label("claude-notes"))
        self.assertIsNone(match_label("atuin › chifeng@Mac:/Volumes/X"))
        self.assertIsNone(match_label("build logs"))
        # Review finding 10: a kind-name prefix counts; the inner title wins.
        self.assertEqual(match_label("claude › my repo"), "claude")
        self.assertEqual(match_label("codex › auth"), "codex")
        self.assertEqual(match_label("claude › OC | session"), "opencode")

    def test_resolution_order(self):
        mapping = {"w1:p1": "codex"}
        self.assertEqual(resolve_kind("w1:p1", "OC | x", "claude", mapping), ("codex", "mapping"))
        self.assertEqual(resolve_kind("w1:p2", "OC | x", "claude", mapping), ("opencode", "title"))
        self.assertEqual(resolve_kind("w1:p2", "zsh", "claude", mapping), ("claude", "label"))
        self.assertEqual(resolve_kind("w1:p2", "zsh", "notes", mapping), (None, "none"))
        self.assertEqual(resolve_kind("w1:p2", "OC | x", None, {}, title_matching=False), (None, "none"))


class ProcessMatchTests(unittest.TestCase):
    def test_executable_and_interpreter_forms(self):
        self.assertTrue(process_matches(["/Users/me/.opencode/bin/opencode"], ["opencode"]))
        self.assertTrue(process_matches(["claude", "--resume"], ["claude"]))
        self.assertTrue(process_matches(["node", "/x/node_modules/@openai/codex/bin/codex.js"], ["codex"]))
        self.assertTrue(process_matches(["node", "/x/node_modules/@anthropic-ai/claude-code/cli.js"],
                                        ["claude", "claude-code"]))
        self.assertTrue(process_matches(["python3", "/tmp/fakebin/grok"], ["grok"]))
        framework = "/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/" \
                    "Resources/Python.app/Contents/MacOS/Python"
        self.assertTrue(process_matches([framework, "/tmp/fake/opencode", "ctl"], ["opencode"]))
        self.assertFalse(process_matches(["opencode-helper"], ["opencode"]))
        self.assertFalse(process_matches(["vim", "claude.md"], ["claude"]))
        self.assertFalse(process_matches(["node", "server.js"], ["codex"]))
        self.assertFalse(process_matches([], ["codex"]))
        # Review finding 9.2: several interpreter options before the script.
        self.assertTrue(process_matches(["node", "--no-warnings", "--max-old-space-size=4096", "/x/codex.js"], ["codex"]))
        self.assertTrue(process_matches(["python3", "-u", "-O", "/tmp/grok"], ["grok"]))


if __name__ == "__main__":
    unittest.main()
