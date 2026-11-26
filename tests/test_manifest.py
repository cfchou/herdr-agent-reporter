"""herdr-plugin.toml uses only fields the installed Herdr accepts.

The allowed field names come from the installed ``herdr api schema --json``
when herdr is available, else from the Herdr 0.9.5 schema recorded below.
``herdr plugin link`` on an isolated test server is the end-to-end check (see
README, "Validation").
"""

import json
import os
import shutil
import subprocess
import unittest

from tests.fakes import ROOT
from agent_screen_reporter import PLUGIN_ID, tomlmini

RUNTIME_FIELDS = {"plugin_id", "manifest_path", "plugin_root", "enabled", "source", "warnings"}
SCHEMA_095 = {
    "top": {"id", "name", "version", "min_herdr_version", "description", "platforms",
            "build", "startup", "panes", "actions", "events", "link_handlers"},
    "PluginManifestPane": {"id", "title", "command", "description", "placement", "platforms", "width", "height"},
    "PluginManifestStartup": {"command", "platforms"},
    "PluginManifestAction": {"id", "title", "description", "command", "contexts", "platforms"},
    "PluginPanePlacement": {"overlay", "popup", "split", "tab", "zoomed"},
    "PluginPlatform": {"linux", "macos", "windows"},
    "PluginActionContext": {"global", "workspace", "tab", "pane", "selection"},
}


def installed_schema():
    herdr = os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr")
    if not herdr:
        return None
    try:
        out = subprocess.run([herdr, "api", "schema", "--json"], capture_output=True, timeout=20, check=True).stdout
        defs = json.loads(out)["schemas"]["success_response"]["$defs"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return None
    top = (set(defs["InstalledPluginInfo"]["properties"]) - RUNTIME_FIELDS) | {"id"}
    schema = {"top": top}
    for name in ("PluginManifestPane", "PluginManifestStartup", "PluginManifestAction"):
        schema[name] = set(defs[name]["properties"])
    for name in ("PluginPanePlacement", "PluginPlatform", "PluginActionContext"):
        schema[name] = set(defs[name]["enum"])
    return schema


class ManifestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "herdr-plugin.toml"), encoding="utf-8") as fh:
            cls.manifest = tomlmini.loads(fh.read())
        cls.schema = installed_schema() or SCHEMA_095

    def test_identity(self):
        m = self.manifest
        self.assertEqual(m["id"], PLUGIN_ID)
        self.assertEqual(m["name"], "Agent Screen Reporter")
        self.assertEqual(m["min_herdr_version"], "0.9.5")

    def test_only_supported_fields(self):
        s = self.schema
        self.assertLessEqual(set(self.manifest), s["top"])
        self.assertLessEqual(set(self.manifest["platforms"]), s["PluginPlatform"])
        for entry in self.manifest["startup"]:
            self.assertLessEqual(set(entry), s["PluginManifestStartup"])
        for entry in self.manifest.get("panes", []):
            self.assertLessEqual(set(entry), s["PluginManifestPane"])
            self.assertIn(entry["placement"], s["PluginPanePlacement"])
        for entry in self.manifest["actions"]:
            self.assertLessEqual(set(entry), s["PluginManifestAction"])
            self.assertLessEqual(set(entry.get("contexts", [])), s["PluginActionContext"])

    def test_headless_no_panes(self):
        self.assertNotIn("panes", self.manifest)

    def test_startup_and_start_action_run_the_reporter(self):
        self.assertEqual([s["command"][-1] for s in self.manifest["startup"]], ["run"])
        actions = {a["id"]: a["command"][-1] for a in self.manifest["actions"]}
        self.assertEqual(actions, {"start": "run", "stop": "stop", "status": "status"})
        self.assertNotIn("events", self.manifest)  # no event hook can spawn helpers

    def test_commands_exist(self):
        for section in ("startup", "actions"):
            for entry in self.manifest[section]:
                script = os.path.join(ROOT, entry["command"][1])
                self.assertTrue(os.path.isfile(script), script)


if __name__ == "__main__":
    unittest.main()
