"""Exercise fnOS callbacks against a disposable package and private data directory."""

import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
ENTRY = "com.hermes.agent.Application"


@unittest.skipUnless(sys.platform.startswith("linux"), "fnOS callbacks use Linux file permissions and Bash")
class CallbackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = self.root / "app"
        self.var = self.root / "private data"
        self.ui = self.app / "ui/config"
        self.config = self.var / "fnos.env"
        self.password = self.var / ".pending_password"
        self.trigger = self.var / ".trigger_update"
        self.log = self.root / "error"
        self.ui.parent.mkdir(parents=True)
        self.ui.write_bytes((ROOT / "app/ui/config").read_bytes())
        self.ui.chmod(0o644)
        self.var.mkdir()
        self.cmd = ROOT / "cmd"
        self.env = {
            "TRIM_PKGVAR": str(self.var), "TRIM_APPDEST": str(self.app),
            "TRIM_TEMP_LOGFILE": str(self.log), "hermes_port": "9234",
            "hermes_password": "wizard-pass", "hermes_trigger_update": "true",
        }

    def invoke(self, action, *, failure=None, limit=None, **settings):
        self.log.unlink(missing_ok=True)
        command = ["bash", str(self.cmd / f"{action}_callback")]
        if limit is not None:
            command = ["bash", "-c", 'ulimit -f "$1" && shift && exec "$@"', "bash", str(limit), *command]
        env = {**self.env, **settings}
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
        if failure is None:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(self.log.exists())
        else:
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(failure, result.stderr)
            if env["hermes_password"]:
                self.assertNotIn(env["hermes_password"], result.stderr)
            if limit != 0:
                self.assertEqual(self.log.read_text(), result.stderr.strip())

    def snapshot(self):
        return {
            path: (path.stat().st_mode, path.read_bytes() if path.is_file() else None)
            for folder in (self.var, self.ui.parent) for path in folder.rglob("*")
        }

    def test_install_config_and_upgrade_using_packaged_helper(self):
        # The installed cmd directory need not be next to the application files.
        self.cmd = self.root / "hooks/cmd"
        self.cmd.mkdir(parents=True)
        for name in ("install", "config", "upgrade"):
            shutil.copyfile(ROOT / f"cmd/{name}_callback", self.cmd / f"{name}_callback")
        (self.app / "server").mkdir()
        shutil.copyfile(ROOT / "app/server/callbacks.py", self.app / "server/callbacks.py")
        account = "it's an admin"
        self.invoke("install", hermes_username=account, hermes_mirror="huawei")
        values = dict(word.split("=", 1) for word in shlex.split(self.config.read_text()))
        self.assertEqual(values["HERMES_USERNAME"], account)
        self.assertEqual(values["HERMES_PORT"], "9234")
        self.assertEqual(values["HERMES_MIRROR"], "huawei")
        self.assertEqual(self.password.read_text(), "wizard-pass\n")
        self.assertFalse(self.trigger.exists())
        self.assertEqual(json.loads(self.ui.read_text())[".url"][ENTRY]["port"], "9234")

        # The unpacked layout also works without TRIM_APPDEST.
        self.cmd = self.cmd.rename(self.root / "cmd")
        del self.env["TRIM_APPDEST"]
        self.invoke("config", hermes_port="9345", hermes_password="")
        self.assertEqual(self.password.read_text(), "wizard-pass\n")
        self.assertEqual(self.trigger.read_bytes(), b"")
        for path in (self.config, self.password, self.trigger):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.ui.stat().st_mode), 0o644)
        self.invoke("config", hermes_password="new-password", hermes_trigger_update="false")
        self.assertEqual(self.password.read_text(), "new-password\n")
        self.assertFalse(self.trigger.exists())
        self.config.write_text("HERMES_PORT='9456'\n")
        self.invoke("upgrade")
        self.assertEqual(json.loads(self.ui.read_text())[".url"][ENTRY]["port"], "9456")
        self.assertEqual(self.config.read_text(), "HERMES_PORT='9456'\n")

    def test_first_install_failure_leaves_no_settings_or_password(self):
        initial_ui = self.ui.read_bytes()
        self.invoke("install", failure=".pending_password", limit=1, hermes_password="x" * 2048)
        self.assertFalse(any(item.is_file() for item in self.var.rglob("*")))
        self.assertEqual(self.ui.read_bytes(), initial_ui)

    def test_file_size_limit_does_not_publish_partial_files(self):
        self.invoke("install")
        self.trigger.write_bytes(b"old")
        before = self.snapshot()
        for action in ("install", "config"):
            for name, field in (("fnos.env", "hermes_username"), (".pending_password", "hermes_password")):
                with self.subTest(action=action, file=name):
                    self.invoke(action, failure=name, limit=1, hermes_port="9678", **{field: "x" * 2048})
                    self.assertEqual(self.snapshot(), before)
        # Even if the log cannot be written, the error must reach stderr.
        self.invoke("config", failure="fnos.env", limit=0)
        self.assertEqual(self.snapshot(), before)

    def test_invalid_destinations_preserve_other_files(self):
        self.invoke("install")
        for path in (self.config, self.password, self.trigger):
            path.unlink(missing_ok=True)
            path.mkdir()
            for trigger in ("false", "true"):
                with self.subTest(file=path.name, trigger=trigger):
                    before = self.snapshot()
                    self.invoke("config", failure=path.name, hermes_port="9456", hermes_trigger_update=trigger)
                    self.assertEqual(self.snapshot(), before)
            path.rmdir()
            path.write_text("old\n")

    def test_desktop_error_aborts_all_three_callbacks(self):
        self.invoke("install")
        self.config.write_text("HERMES_PORT=9456\n")
        data = json.loads(self.ui.read_text())
        data[".url"][ENTRY]["title"] = "x" * 2048
        self.ui.write_text(json.dumps(data))
        for action in ("install", "config", "upgrade"):
            with self.subTest(action=action):
                before = self.snapshot()
                self.invoke(action, failure="ui/config", limit=1, hermes_port="9456", hermes_password="changed")
                self.assertEqual(self.snapshot(), before)
        self.ui.write_text("{}")
        self.invoke("upgrade", failure="ui/config")
        self.assertEqual(self.ui.read_text(), "{}")
        self.ui.unlink()
        self.invoke("upgrade", failure="ui/config")

    def test_upgrade_skips_unneeded_desktop_writes(self):
        original = self.ui.stat().st_ino
        self.invoke("upgrade", limit=0)
        self.config.write_text("HERMES_PORT=9120\n")
        self.invoke("upgrade", limit=0)
        self.assertEqual(self.ui.stat().st_ino, original)
        self.config.write_text("HERMES_PORT=0000\n")
        self.invoke("upgrade", failure="fnos.env")
        self.assertEqual(self.ui.stat().st_ino, original)

    def test_late_replace_failure_restores_removed_and_replaced_files(self):
        self.config.write_text("HERMES_PORT=9120\n")
        self.trigger.write_bytes(b"old")
        before = self.snapshot()
        apply = runpy.run_path(str(ROOT / "app/server/callbacks.py"))["apply"]
        replace = os.replace

        def fail_desktop(source, target):
            if target == self.ui:
                self.assertIn("HERMES_PORT=9234", self.config.read_text())
                self.assertTrue(self.password.exists())
                self.assertFalse(self.trigger.exists())
                raise PermissionError("desktop busy")
            return replace(source, target)

        with (
            mock.patch.dict(os.environ, hermes_password="changed", hermes_trigger_update="false"),
            mock.patch("os.replace", side_effect=fail_desktop),
            self.assertRaisesRegex(PermissionError, "desktop busy"),
        ):
            apply("config", str(self.app), str(self.var), "9234", "admin", "", "stable", "direct", "")
        self.assertEqual(self.snapshot(), before)
