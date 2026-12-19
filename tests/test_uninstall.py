"""Exercise the packaged uninstall entrypoint against a disposable fnOS layout."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform.startswith("linux"), "fnOS uses Linux directory descriptors and /proc")
class UninstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.private = self.root / "vol2/@appdata/com.hermes.agent"
        self.workspace = self.root / "vol3/@appshare/hermes/workspace"
        self.other = self.workspace.parent / "notes.txt"
        self.secret = self.private / "home/.env"
        self.document = self.workspace / "document.txt"
        self.hook = self.root / "cmd/uninstall_init"
        self.main = self.root / "cmd/main"
        self.script = self.root / "app/server/uninstall.py"
        for path in (self.secret, self.document, self.other, self.hook, self.script):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("keep me", encoding="utf-8")
        (self.private / "home/workspace").symlink_to(self.workspace)
        (self.workspace / "external").symlink_to(self.other.parent)
        shutil.copy2(ROOT / "cmd/uninstall_init", self.hook)
        self.main.write_text("#!/bin/sh\n[ \"$1\" = stop ]\n")
        # Change only the volume prefix in the test copy. The real helper never
        # accepts an override of its deletion boundary from the environment.
        src = (ROOT / "app/server/uninstall.py").read_text(encoding="utf-8")
        self.script.write_text(src.replace('VOLUME = r"/vol', 'VOLUME = r"' + re.escape(str(self.root)) + '/vol'), encoding="utf-8")
        self.env = {
            "TRIM_APP_STATUS": "UNINSTALL", "TRIM_APPNAME": "com.hermes.agent",
            "TRIM_PKGVAR": str(self.private), "TRIM_TEMP_LOGFILE": str(self.root / "error"),
            "TRIM_DATA_SHARE_PATHS": f"{self.workspace}:{self.other.parent}",
            "TRIM_DATA_ACCESSIBLE_PATHS": str(self.other.parent),
        }

    def invoke(self, *, success=True, **params):
        res = subprocess.run(["bash", str(self.hook)], env={**self.env, **params}, capture_output=True, text=True)
        if success:
            self.assertEqual(res.returncode, 0, res.stderr)
        else:
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("数据清理未完成", (self.root / "error").read_text(encoding="utf-8"))
        self.assertEqual(self.other.read_text(), "keep me")

    def test_wizard_opt_in_and_missing_or_unknown_values(self):
        wizard = json.loads((ROOT / "wizard/uninstall").read_text(encoding="utf-8"))
        fields = {item["field"]: item for step in wizard for item in step["items"] if "field" in item}
        self.assertEqual(set(fields), {"hermes_uninstall_private", "hermes_uninstall_workspace"})
        for item in fields.values():
            self.assertEqual(item["type"], "radio")
            self.assertEqual(item["initValue"], "keep")
            self.assertEqual([o["value"] for o in item["options"]], ["keep", "delete"])
        self.invoke()
        for value in ("", "keep", "true", "DELETE", "1"):
            self.invoke(**dict.fromkeys(fields, value))
        self.assertTrue(self.secret.exists() and self.document.exists())

    def test_private_only_keeps_workspace_and_other_shares(self):
        self.invoke(hermes_uninstall_private="delete")
        self.assertFalse(self.private.exists())
        self.assertTrue(self.document.exists())

    def test_workspace_only_keeps_private_data(self):
        self.invoke(hermes_uninstall_workspace="delete")
        self.assertTrue(self.secret.exists())
        self.assertFalse(self.workspace.exists())

    def test_stop_before_clearing_both_and_repeat(self):
        (self.private / "hermes-supervisor.pid").touch()
        self.main.write_text('test "$1" = stop || exit 1\n[ ! -d "$TRIM_PKGVAR" ] || test -f "$TRIM_PKGVAR/home/.env" || exit 1\n[ ! -e "'+str(self.document)+'" ] || test -f "'+str(self.document)+'" || exit 1\ntouch "'+str(self.root / "stopped")+'"\n')
        for _ in range(2):
            self.invoke(hermes_uninstall_private="delete", hermes_uninstall_workspace="delete")
            self.assertFalse(self.private.exists() or self.workspace.exists())

    def test_stop_even_if_pid_files_are_missing(self):
        marker = self.root / "stop-called"
        self.main.write_text('test "$1" = stop && touch "' + str(marker) + '"\n')
        self.invoke(hermes_uninstall_workspace="delete")
        self.assertTrue(marker.exists())
        self.assertTrue(self.secret.exists())
        self.assertFalse(self.workspace.exists())

    def test_preflight_all_selections_and_refuse_unknown_paths(self):
        for key, raw in (("TRIM_PKGVAR", ""), ("TRIM_PKGVAR", "/"), ("TRIM_APP_STATUS", "UPGRADE"),
                         ("TRIM_DATA_SHARE_PATHS", ""), ("TRIM_DATA_SHARE_PATHS", str(self.workspace.parent)),
                         ("TRIM_DATA_SHARE_PATHS", str(self.private)), ("TRIM_PKGVAR", str(self.workspace))):
            self.invoke(success=False, hermes_uninstall_private="delete", hermes_uninstall_workspace="delete", **{key: raw})
            self.assertTrue(self.secret.exists() and self.document.exists())
        moved = self.workspace.rename(self.workspace.parent / "moved")
        self.workspace.symlink_to(moved)
        self.invoke(success=False, hermes_uninstall_private="delete", hermes_uninstall_workspace="delete")
        self.assertTrue(self.secret.exists() and self.document.exists())

    def test_stop_failure_aborts_cleanup(self):
        (self.private / "gateway-child.pid").touch()
        self.main.write_text("exit 1\n")
        self.invoke(success=False, hermes_uninstall_private="delete", hermes_uninstall_workspace="delete")
        self.assertTrue(self.secret.exists() and self.document.exists())
