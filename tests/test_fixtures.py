"""Known agent screens, classified by the *installed* Herdr detection manifests.

Each fixture is ``<kind>-<expected state>.txt``. The test runs the real
``herdr agent explain --file`` so it proves the reporter defers to Herdr's
manifests. It is skipped when herdr is not installed. If a manifest update
changes a verdict, update the fixture to the agent's current UI.
"""

import glob
import os
import shutil
import unittest

from tests.fakes import ROOT
from agent_screen_reporter import SUPPORTED_KINDS
from agent_screen_reporter.classify import Classifier, from_explain, remove_stale_screens
from agent_screen_reporter.herdr import Herdr

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "screens")


def fixtures():
    for path in sorted(glob.glob(os.path.join(FIXTURES, "*.txt"))):
        kind, state = os.path.basename(path)[:-4].split("-", 1)
        with open(path, encoding="utf-8") as fh:
            yield kind, state, fh.read()


class FixtureCoverageTests(unittest.TestCase):
    def test_every_kind_has_idle_working_blocked(self):
        have = {(k, s) for k, s, _ in fixtures()}
        for kind in SUPPORTED_KINDS:
            for state in ("idle", "working", "blocked"):
                self.assertIn((kind, state), have)


@unittest.skipUnless(shutil.which("herdr") or os.environ.get("HERDR_BIN_PATH"), "herdr not installed")
class InstalledManifestTests(unittest.TestCase):
    def setUp(self):
        self.herdr = Herdr()
        self.classifier = Classifier(lambda path, kind: self.herdr.explain_file(path, kind, timeout=20))

    def test_fixture_screens(self):
        for kind, state, text in fixtures():
            with self.subTest(kind=kind, state=state):
                result = self.classifier.classify(kind, text)
                self.assertEqual(result.state, state, f"{kind}: matched {result.describe()}")

    def test_unknown_label_is_unknown(self):
        result = self.classifier.classify("not-an-agent", "anything")
        self.assertEqual(result.state, "unknown")


class ExplainParsingTests(unittest.TestCase):
    def test_done_maps_to_idle_and_previews_are_dropped(self):
        c = from_explain({"state": "done", "matched_rule": {"id": "r"}, "region_preview": "secret"})
        self.assertEqual((c.state, c.rule), ("idle", "r"))
        self.assertNotIn("secret", repr(c))

    def test_unknown_agent_and_skip(self):
        self.assertEqual(from_explain({"state": "idle", "fallback_reason": "unknown_agent"}).state, "unknown")
        self.assertTrue(from_explain({"state": "unknown", "skip_state_update": True}).skip_update)
        self.assertEqual(from_explain({"state": "weird"}).state, "unknown")

    def test_temp_screen_file_is_private_and_removed(self):
        seen = {}

        def explain(path, kind):
            seen["mode"] = os.stat(path).st_mode & 0o777
            seen["path"] = path
            return {"state": "working", "matched_rule": {"id": "x"}}

        result = Classifier(explain).classify("codex", "screen")
        self.assertEqual(result.state, "working")
        self.assertEqual(seen["mode"], 0o600)
        self.assertFalse(os.path.exists(seen["path"]))

    def test_stale_screens_removed_for_this_server_only(self):
        # Review finding 7: a killed reporter's finally never ran.
        import tempfile
        d = tempfile.mkdtemp(prefix="asr-tmp-")
        self.addCleanup(shutil.rmtree, d, True)
        for name in ("screen-aaa-1.txt", "screen-aaa-2.txt", "screen-bbb-1.txt", "notes.txt"):
            open(os.path.join(d, name), "w").close()
        self.assertEqual(remove_stale_screens(d, "screen-aaa-"), 2)
        self.assertEqual(sorted(os.listdir(d)), ["notes.txt", "screen-bbb-1.txt"])
        seen = {}
        Classifier(lambda path, kind: seen.setdefault("p", path) and {"state": "idle"}, d,
                   prefix="screen-aaa-").classify("codex", "x")
        self.assertTrue(os.path.basename(seen["p"]).startswith("screen-aaa-"))


if __name__ == "__main__":
    unittest.main()
