import os
import tempfile
import unittest

from tests.fakes import ROOT
from agent_screen_reporter import config, tomlmini


class TomlMiniTests(unittest.TestCase):
    def test_subset(self):
        data = tomlmini.loads(
            '# comment\n'
            'a = 1\nb = -2.5\nc = true\nd = "x\\ty \\u00e9"\ne = \'lit\\eral\'\n'
            'f = [\n  "one", # c\n  "two",\n]\n'
            '[t."w33:p12"]\nk = "v"\n'
            '[[items]]\nid = "a"\n[[items]]\nid = "b"\n'
        )
        self.assertEqual(data["a"], 1)
        self.assertEqual(data["b"], -2.5)
        self.assertIs(data["c"], True)
        self.assertEqual(data["d"], "x\ty \u00e9")
        self.assertEqual(data["e"], "lit\\eral")
        self.assertEqual(data["f"], ["one", "two"])
        self.assertEqual(data["t"]["w33:p12"], {"k": "v"})
        self.assertEqual(data["items"], [{"id": "a"}, {"id": "b"}])

    def test_errors_carry_line_numbers(self):
        for bad in ['a = {x = 1}', 'a = 1\na = 2', '[t]\n[t]', 'a = "open', 'a = nope']:
            with self.subTest(bad=bad):
                with self.assertRaises(tomlmini.TomlError) as ctx:
                    tomlmini.loads(bad)
                self.assertIn("line", str(ctx.exception))

    def test_matches_tomllib_on_example(self):
        try:
            import tomllib
        except ImportError:
            self.skipTest("tomllib needs Python 3.11+")
        with open(os.path.join(ROOT, "examples", "config.toml"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertEqual(tomlmini.loads(text), tomllib.loads(text))


class ConfigTests(unittest.TestCase):
    def test_example_config_is_valid(self):
        cfg = config.load(os.path.join(ROOT, "examples", "config.toml"))
        self.assertEqual(cfg.warnings, [])
        self.assertEqual(cfg.pane_kinds["w33:p12"], "opencode")
        self.assertEqual(cfg.pane_kinds["w2H:p8"], "unknown")

    def test_missing_file_means_defaults(self):
        cfg = config.load("/nonexistent/asr/config.toml")
        self.assertIsNone(cfg.path)
        self.assertEqual(cfg.pane_kinds, {})
        self.assertTrue(cfg.process_check)

    def test_bad_values_fall_back_with_warnings(self):
        cfg = config.from_mapping({
            "poll_interval_ms": 10,
            "pane_kinds": {"w1:p1": "gemini", "w1:p2": "Antigravity"},
            "process_names": {"codex": []},
            "log_level": "loud",
            "pane_placement": "tab",  # pane mode is gone: an unknown key now
        })
        self.assertEqual(cfg.poll_interval_ms, 250)
        self.assertEqual(cfg.pane_kinds, {"w1:p1": "unknown", "w1:p2": "agy"})
        self.assertEqual(cfg.process_names["codex"], ("codex",))
        self.assertEqual(cfg.log_level, "info")
        self.assertEqual(len(cfg.warnings), 5)

    def test_unparseable_file_uses_defaults(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as fh:
            fh.write("pane_kinds = {")
        try:
            cfg = config.load(fh.name)
        finally:
            os.unlink(fh.name)
        self.assertTrue(cfg.warnings and "cannot parse" in cfg.warnings[0])

    def test_config_path_follows_herdr_env(self):
        env = {"HERDR_PLUGIN_CONFIG_DIR": "/x/plugins/config/local.agent-screen-reporter"}
        self.assertEqual(config.default_config_path(env), "/x/plugins/config/local.agent-screen-reporter/config.toml")
        self.assertEqual(config.default_config_path({"ASR_CONFIG": "/y.toml"}), "/y.toml")


if __name__ == "__main__":
    unittest.main()
