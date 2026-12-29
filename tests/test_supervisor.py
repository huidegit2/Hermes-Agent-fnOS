#!/usr/bin/env python3
"""Unit & integration tests for Hermes Agent native fnOS packaging."""

from __future__ import annotations

import importlib.util
from http.cookiejar import CookieJar
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
SUPERVISOR_PATH = ROOT / "app" / "server" / "supervisor.py"


def load_supervisor():
    spec = importlib.util.spec_from_file_location("hermes_fnos_supervisor", SUPERVISOR_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestHermesFnOSPackaging(unittest.TestCase):
    def test_metadata_and_wizards_valid(self) -> None:
        manifest_text = (ROOT / "manifest").read_text(encoding="utf-8")
        self.assertIn("display_name          = Hermes Agent", manifest_text)
        self.assertIn("appname               = com.hermes.agent", manifest_text)
        for rel in ("config/privilege", "config/resource", "app/ui/config", "wizard/install", "wizard/config", "wizard/upgrade", "wizard/uninstall"):
            data = json.loads((ROOT / rel).read_text(encoding="utf-8"))
            self.assertIsNotNone(data, f"{rel} should parse as JSON")
        for icon in ("ICON.PNG", "ICON_256.PNG", "app/ui/images/icon_64.png", "app/ui/images/icon_256.png"):
            p = ROOT / icon
            self.assertTrue(p.is_file() and p.stat().st_size > 1000, f"missing icon {icon}")

    def test_stale_install_guard_preserves_data_and_refuses_outside_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            appdata = root / "appdata"
            install = appdata / "hermes-agent"
            install.mkdir(parents=True)
            marker = install / "important-user-file.txt"
            marker.write_text("preserve", encoding="utf-8")
            sup = load_supervisor()
            sup.VAR_DIR = appdata
            sup.INSTALL_DIR = install
            sup.preserve_stale_install(lambda _: None)
            backups = list(appdata.glob("hermes-agent.broken-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / marker.name).read_text(encoding="utf-8"), "preserve")
            self.assertFalse(install.exists())

            outside = root / "outside"
            outside.mkdir()
            unsafe_target = outside / "hermes-agent"
            unsafe_target.mkdir()
            sup.INSTALL_DIR = unsafe_target
            with self.assertRaises(RuntimeError):
                sup.preserve_stale_install(lambda _: None)
            self.assertTrue(unsafe_target.exists())
            sup.INSTALL_DIR = install
            install.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(RuntimeError):
                sup.preserve_stale_install(lambda _: None)
            install.unlink()
            (install / ".git").mkdir(parents=True)
            sup.preserve_stale_install(lambda _: None)
            self.assertTrue((install / ".git").is_dir())

    def test_online_repair_runs_before_the_upstream_installer(self):
        sup = load_supervisor()
        with tempfile.TemporaryDirectory() as td:
            sup.VAR_DIR = Path(td)
            sup.BOOTSTRAP_PENDING_FILE = sup.VAR_DIR / '.bootstrap-pending'
            sup.INSTALL_DIR = sup.VAR_DIR / "hermes-agent"
            sup.INSTALL_DIR.mkdir()
            state = sup.PortalState("bootstrap")

            def installer(*args, **kwargs):
                self.assertFalse(sup.INSTALL_DIR.exists())
                self.assertEqual(len(list(sup.VAR_DIR.glob("hermes-agent.broken-*"))), 1)
                return 0

            with (
                mock.patch.object(sup, "run_logged_cmd", side_effect=installer) as run,
                mock.patch.object(sup, "stage_bundled_uv"),
                mock.patch.object(sup, "preseed_declined_packages"),
                mock.patch.object(sup, "webapp_dist_ready", return_value=True),
                mock.patch.object(sup.shutil, "which", return_value="tool"),
            ):
                sup.run_online_bootstrap({"PATH": ""}, {}, state)
                run.assert_called_once()

    def test_callbacks_and_port_sync(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            app_dir = td_path / "app"
            var_dir = td_path / "var"
            share_dir = td_path / "share" / "workspace"
            (app_dir / "ui").mkdir(parents=True)
            shutil.copy2(ROOT / "app" / "ui" / "config", app_dir / "ui" / "config")

            env = os.environ.copy()
            env.update({
                "TRIM_APPDEST": str(app_dir),
                "TRIM_PKGVAR": str(var_dir),
                "TRIM_DATA_SHARE_PATHS": str(share_dir),
                "hermes_port": "9234",
                "hermes_username": "tester",
                "hermes_password": "secret-password-123",
                "hermes_proxy": "http://192.168.1.2:7890",
                "hermes_channel": "main",
            })
            res = subprocess.run(["bash", str(ROOT / "cmd" / "install_callback")], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

            ui_cfg = json.loads((app_dir / "ui" / "config").read_text(encoding="utf-8"))
            self.assertEqual(ui_cfg[".url"]["com.hermes.agent.Application"]["port"], "9234")
            self.assertTrue((var_dir / ".pending_password").is_file())
            self.assertEqual((var_dir / ".pending_password").read_text(encoding="utf-8").strip(), "secret-password-123")
            self.assertTrue(share_dir.is_dir())

            # Test config_callback triggering upstream update while keeping password untouched
            env["hermes_port"] = "9345"
            env["hermes_password"] = ""
            env["hermes_trigger_update"] = "true"
            res2 = subprocess.run(["bash", str(ROOT / "cmd" / "config_callback")], env=env, capture_output=True, text=True)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertTrue((var_dir / ".trigger_update").is_file())
            ui_cfg2 = json.loads((app_dir / "ui" / "config").read_text(encoding="utf-8"))
            self.assertEqual(ui_cfg2[".url"]["com.hermes.agent.Application"]["port"], "9345")

            # Test upgrade_callback restoring custom port over fresh default app/ui/config
            shutil.copy2(ROOT / "app" / "ui" / "config", app_dir / "ui" / "config")
            res3 = subprocess.run(["bash", str(ROOT / "cmd" / "upgrade_callback")], env=env, capture_output=True, text=True)
            self.assertEqual(res3.returncode, 0, res3.stderr)
            ui_cfg3 = json.loads((app_dir / "ui" / "config").read_text(encoding="utf-8"))
            self.assertEqual(ui_cfg3[".url"]["com.hermes.agent.Application"]["port"], "9345")

            # Reject invalid proxy scheme and leading-zero port in callbacks
            bad_proxy_env = dict(env, hermes_proxy="ftp://192.168.1.2:21")
            res_bad_proxy = subprocess.run(["bash", str(ROOT / "cmd" / "install_callback")], env=bad_proxy_env, capture_output=True, text=True)
            self.assertNotEqual(res_bad_proxy.returncode, 0)
            bad_port_env = dict(env, hermes_port="09120")
            res_bad_port = subprocess.run(["bash", str(ROOT / "cmd" / "config_callback")], env=bad_port_env, capture_output=True, text=True)
            self.assertNotEqual(res_bad_port.returncode, 0)

    def test_supervisor_portal_and_relocation(self) -> None:
        sup = load_supervisor()
        theme = importlib.util.spec_from_file_location("hermes_fnos_portal_theme_test", ROOT / "app/server/portal_theme.py")
        portal_theme = importlib.util.module_from_spec(theme)
        assert theme.loader is not None
        theme.loader.exec_module(portal_theme)
        upstream_template = """<!doctype html>
<html lang="en"><head>
<title>Sign in — Hermes Agent</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css?family=Example">
<style>
  :root {{ --background: #170d02; }}
</style>
</head><body><main>
<div class="brand">Nous<span class="dot"></span>Research</div>
<h1>Sign in</h1>
<p class="subtitle">Choose a sign-in method to continue to the Hermes Agent dashboard.</p>
<div class="provider-list">{provider_buttons}</div>
<footer><span class="sep"></span>Public bind &middot; Auth required<span class="sep"></span></footer>
</main>{password_script}</body></html>"""
        themed_login = portal_theme.style_login(upstream_template, ".test { color: #0000f2; }")
        self.assertIn('id="hermes-fnos-theme"', themed_login)
        self.assertIn("color: #0000f2", themed_login)
        self.assertIn("{provider_buttons}", themed_login)
        self.assertIn("{password_script}", themed_login)
        self.assertNotIn("fonts.googleapis.com", themed_login)
        self.assertIn("Hermes Agent</div>", themed_login)
        self.assertIn('lang="zh-CN"', themed_login)
        self.assertIn("<h1>管理员登录</h1>", themed_login)
        self.assertIn("局域网访问", themed_login)
        rendered_login = themed_login.format(provider_buttons='<a class="provider-btn">Provider</a>', password_script="")
        self.assertIn(".test { color: #0000f2; }", rendered_login)
        self.assertIn("Provider</a>", rendered_login)
        self.assertNotIn("{{", rendered_login)
        localized_form = portal_theme.localize_password_form(
            '<form class="provider-form"><div class="form-title">Sign in with Password</div>'
            '<span class="field-label">Username</span><span class="field-label">Password</span>'
            '<button class="provider-btn" type="submit">Sign in</button></form>'
        )
        self.assertIn("账号密码登录", localized_form)
        self.assertIn("管理员账号", localized_form)
        self.assertIn("管理员密码", localized_form)
        self.assertIn(">登录</button>", localized_form)
        localized_script = portal_theme.localize_password_script(
            "var msg = 'Invalid username or password.'; var e = 'Network error. Please try again.';"
        )
        self.assertIn("账号或密码错误。", localized_script)
        self.assertIn("网络异常，请检查连接后重试。", localized_script)
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            sup.VAR_DIR = td_path
            sup.HOME_DIR = td_path / "userhome"
            sup.HERMES_HOME = td_path / "home"
            sup.INSTALL_DIR = td_path / "hermes-agent"
            sup.RUNTIME_DIR = sup.HERMES_HOME / "tools"
            sup.CONFIG_ENV = td_path / "fnos.env"
            sup.PENDING_PASS_FILE = td_path / ".pending_password"
            sup.TRIGGER_UPDATE_FILE = td_path / ".trigger_update"
            sup.DEFAULTS_APPLIED_FILE = td_path / ".fnos_defaults_applied"
            sup.PORTAL_ACTIVE_FILE = td_path / ".portal_active"
            sup.RUNTIME_ENV_FILE = td_path / ".gateway-runtime.env"

            # Test fallback config.yaml webapp + default zh patching
            sup.HERMES_HOME.mkdir(parents=True, exist_ok=True)
            (sup.HERMES_HOME / "config.yaml").write_text("model: test\n", encoding="utf-8")
            sup.patch_webapp_config({}, {"HERMES_PORT": "9456"}, lambda _m: None)
            cfg = (sup.HERMES_HOME / "config.yaml").read_text(encoding="utf-8")
            self.assertIn("enabled: true", cfg)
            self.assertIn("host: 0.0.0.0", cfg)
            self.assertIn("port: 9456", cfg)
            self.assertIn("language: zh", cfg)

            # Test path relocation for Full offline seed
            bin_dir = sup.INSTALL_DIR / ".venv" / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            script = bin_dir / "hermes-test"
            script.write_text("#!/tmp/old-seed/hermes-agent/.venv/bin/python\nprint('ok')\n", encoding="utf-8")
            sup.offline_seed.relocate_seed_paths("/tmp/old-seed", str(td_path), lambda _m: None, stage=td_path)
            self.assertIn(str(td_path), script.read_text(encoding="utf-8"))

            # Test ANSI stripping and pre-seeded declined packages
            self.assertEqual(sup.strip_ansi("\x1b[36mvite v8.3.7\x1b[39m"), "vite v8.3.7")
            sup.preseed_declined_packages(lambda _m: None)
            declined_files = list((sup.HERMES_HOME / "installs").glob("*/declined-packages.json"))
            self.assertEqual(len(declined_files), 1)
            declined_data = json.loads(declined_files[0].read_text(encoding="utf-8"))
            self.assertIn("chromium", declined_data["declined"])
            self.assertIn("cua-driver", declined_data["declined"])

            # Test bundled static dist-webapp fast-path extraction + notranslate injection + low-RAM env
            import tarfile as _tf
            sup.PACKAGED_WEBAPP_DIR = td_path / "packaged-webapp" / "dist-webapp"
            fake_dist = td_path / "fake-dist" / "dist-webapp"
            fake_dist.mkdir(parents=True)
            (fake_dist / "index.html").write_text("<!doctype html><html><head><title>Hermes</title></head><body><script src='./assets/app.js'></script></body></html>", encoding="utf-8")
            (fake_dist / 'assets').mkdir()
            (fake_dist / 'assets/app.js').write_text('ok')
            (fake_dist / 'hermes-build.json').write_text(json.dumps({
                'schema': 1, 'product': 'webapp', 'inputs': {'sourceHash': 'a' * 64},
                'outputHash': sup.webapp_dist.output_hash(fake_dist),
            }))
            sup.hermes_bin().parent.mkdir(parents=True, exist_ok=True)
            sup.hermes_bin().touch()
            digest = mock.patch.object(sup.webapp_dist, 'source_hash', return_value='a' * 64)
            digest.start()
            self.addCleanup(digest.stop)
            fake_tar = td_path / "webapp-dist.tar.gz"
            with _tf.open(fake_tar, "w:gz") as tf:
                tf.add(fake_dist, arcname="dist-webapp")
            sup.WEBAPP_DIST_ARCHIVE = fake_tar
            self.assertEqual(sup.publish_available_webapp(lambda _m: None), sup.PACKAGED_WEBAPP_DIR)
            self.assertTrue(sup.webapp_dist_ready())
            patched_html = (sup.PACKAGED_WEBAPP_DIR / "index.html").read_text(encoding="utf-8")
            self.assertIn('name="google" content="notranslate"', patched_html)
            self.assertIn('translate="no"', patched_html)
            self.assertIn('id="hermes-fnos-i18n-guard"', patched_html)
            self.assertIn("hermes.fnos.display.language", patched_html)

            env_map = sup.build_subprocess_env(sup.current_settings())
            self.assertEqual(env_map["HERMES_APP_DIR"], str(sup.APP_DIR))
            self.assertEqual(env_map["MALLOC_ARENA_MAX"], "2")
            self.assertEqual(env_map["MALLOC_MMAP_THRESHOLD_"], "65536")
            self.assertEqual(env_map["MALLOC_TRIM_THRESHOLD_"], "65536")
            self.assertEqual(env_map["HERMES_FNOS_LOWMEM"], "1")
            self.assertIn(str(sup.LOWMEM_PYTHONPATH), env_map.get("PYTHONPATH", ""))
            self.assertEqual(env_map["UV_CONCURRENT_INSTALLS"], "2")
            self.assertEqual(env_map["UV_NO_CONFIG"], "1")
            self.assertEqual(env_map["PIP_CONFIG_FILE"], "/dev/null")
            self.assertEqual(env_map["NODE_OPTIONS"], "--max-old-space-size=512")
            self.assertEqual(env_map["HERMES_WEBAPP_DIST"], str(sup.PACKAGED_WEBAPP_DIR))
            self.assertEqual(sup.resolve_pypi_index({"HERMES_MIRROR": "huawei"}), "https://repo.huaweicloud.com/repository/pypi/simple/")
            self.assertEqual(sup.resolve_pypi_index({"HERMES_MIRROR": "aliyun"}), "https://mirrors.aliyun.com/pypi/simple/")
            self.assertEqual(sup.resolve_pypi_index({"HERMES_MIRROR": "tencent"}), "https://mirrors.cloud.tencent.com/pypi/simple/")
            self.assertEqual(sup.resolve_pypi_index({"HERMES_MIRROR": "custom", "HERMES_PYPI_INDEX": "https://pypi.example/simple/"}), "https://pypi.example/simple/")
            self.assertEqual(sup.resolve_pypi_index({"HERMES_MIRROR": "direct", "HERMES_PYPI_INDEX": "https://stale.example/simple/"}), "")

            # Preset mirror must propagate into build_subprocess_env even if HERMES_PYPI_INDEX is blank,
            # and direct mode must not leak a stale HERMES_PYPI_INDEX.
            huawei_env = sup.build_subprocess_env({"HERMES_PORT": "9120", "HERMES_MIRROR": "huawei", "HERMES_PYPI_INDEX": ""})
            self.assertEqual(huawei_env["UV_INDEX_URL"], "https://repo.huaweicloud.com/repository/pypi/simple/")
            self.assertEqual(huawei_env["PIP_INDEX_URL"], "https://repo.huaweicloud.com/repository/pypi/simple/")
            direct_env = sup.build_subprocess_env({"HERMES_PORT": "9120", "HERMES_MIRROR": "direct", "HERMES_PYPI_INDEX": "https://stale.example/simple/"})
            self.assertNotIn("UV_INDEX_URL", direct_env)
            self.assertNotIn("PIP_INDEX_URL", direct_env)

            # shlex round-trip for values containing single quotes
            sup.save_env_file(sup.CONFIG_ENV, {"HERMES_PORT": "9120", "HERMES_USERNAME": "o'neill", "HERMES_PROXY": "http://u:p'q@127.0.0.1:7890"})
            parsed_env = sup.parse_env_file(sup.CONFIG_ENV)
            self.assertEqual(parsed_env["HERMES_USERNAME"], "o'neill")
            self.assertEqual(parsed_env["HERMES_PROXY"], "http://u:p'q@127.0.0.1:7890")
            sup.CONFIG_ENV.unlink(missing_ok=True)

            sup.write_gateway_runtime_env(env_map, sup.current_settings())
            runtime_env_text = sup.RUNTIME_ENV_FILE.read_text(encoding="utf-8")
            self.assertIn("export HERMES_APP_DIR=", runtime_env_text)
            self.assertIn("export HERMES_FNOS_LOWMEM=1", runtime_env_text)
            self.assertIn("export MALLOC_ARENA_MAX=2", runtime_env_text)
            self.assertIn("export HERMES_WEBAPP_DIST=", runtime_env_text)
            self.assertIn("unset UV_INDEX_URL", runtime_env_text)
            self.assertIn("unset PIP_INDEX_URL", runtime_env_text)

            # Test stale/broken launcher returning exit 127 is rejected so self-repair triggers
            broken_bin = sup.INSTALL_DIR / ".hermes" / "bin" / "hermes"
            broken_bin.parent.mkdir(parents=True, exist_ok=True)
            broken_bin.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
            os.chmod(broken_bin, 0o755)
            self.assertFalse(sup.is_hermes_cli_installed(env_map))
            self.assertFalse(sup.is_hermes_installed(env_map))

            # Healthy launcher returning exit 0 passes
            broken_bin.write_text("#!/bin/sh\necho 'hermes 1.0.6'\nexit 0\n", encoding="utf-8")
            os.chmod(broken_bin, 0o755)
            if os.name == "nt":
                self.assertFalse(sup.is_hermes_cli_installed(env_map))
                self.assertFalse(sup.is_hermes_installed(env_map))
            else:
                self.assertTrue(sup.is_hermes_cli_installed(env_map))
                self.assertTrue(sup.is_hermes_installed(env_map))

            # Test live portal HTTP endpoints and the shared fnOS stylesheet
            port = free_port()
            state = sup.PortalState("bootstrap")
            sup.PENDING_PASS_FILE.unlink(missing_ok=True)
            salt = b"abcdefghijklmnop"
            digest = hashlib.scrypt(b"portal-test-password", salt=salt, n=2**14, r=8, p=1, dklen=32)
            encoded_hash = f"scrypt$16384$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"
            import portal_auth
            auth_config = td_path / "auth-config.yaml"
            pending = td_path / "pending-password"
            missing_pending = td_path / "missing-password"
            def write_auth_config(username: str = "admin") -> None:
                auth_config.write_text(
                    f'dashboard:\n  basic_auth:\n    username: {username}\n    password_hash: "{encoded_hash}"\n',
                    encoding="utf-8",
                )

            write_auth_config()
            with mock.patch.dict(os.environ, {
                "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "",
                "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "",
                "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH": "",
            }):
                self.assertTrue(portal_auth.authenticate("admin", "portal-test-password", "wizard-user", pending, auth_config, "scrypt-client"))
                self.assertFalse(portal_auth.authenticate("admin", "wrong-password", "wizard-user", pending, auth_config, "scrypt-client"))
            pending.write_text("temporary-secret\n", encoding="utf-8")
            self.assertTrue(portal_auth.authenticate("wizard-user", "temporary-secret", "wizard-user", pending, auth_config, "pending-client"))
            self.assertFalse(portal_auth.authenticate("wizard-user", "wrong-password", "wizard-user", pending, auth_config, "pending-client"))
            with mock.patch.dict(os.environ, {
                "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "env-user",
                "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "env-secret",
                "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH": "",
            }):
                self.assertTrue(portal_auth.authenticate("env-user", "env-secret", "wizard-user", missing_pending, auth_config, "env-client"))
                self.assertFalse(portal_auth.authenticate("env-user", "wrong-password", "wizard-user", missing_pending, auth_config, "env-client"))
            with mock.patch.dict(os.environ, {
                "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "",
                "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "",
                "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH": "",
            }):
                write_auth_config(username="service-user")
                self.assertTrue(portal_auth.authenticate("service-user", "portal-test-password", "wizard-user", missing_pending, auth_config, "config-username-client"))
                auth_config.write_text("dashboard:\n  basic_auth:\n    username: legacy-user\n    password: legacy-secret\n", encoding="utf-8")
                self.assertTrue(portal_auth.authenticate("legacy-user", "legacy-secret", "wizard-user", missing_pending, auth_config, "legacy-password-client"))
            for _ in range(portal_auth._AUTH_FAILURE_LIMIT):
                self.assertFalse(portal_auth.authenticate("admin", "wrong-password", "wizard-user", missing_pending, auth_config, "locked-client"))
            self.assertFalse(portal_auth._begin_attempt("locked-client"))
            self.assertEqual(portal_auth.redact_url_credentials("git+https://alice:secret@example.test/repo"), "git+https://[redacted]@example.test/repo")

            (sup.HERMES_HOME / "config.yaml").write_text(
                "dashboard:\n  basic_auth:\n    username: admin\n    password_hash: \"" + encoded_hash + "\"\n", encoding="utf-8"
            )
            state.emit("\x1b[32m测试日志行\x1b[39m")
            state.set_error("访问 https://user:secret@example.test/bootstrap 失败")
            self.assertNotIn("secret", state.snapshot()["error"])
            state.status = "running"
            state.error = ""
            srv = sup.ReusableHTTPServer(("127.0.0.1", port), sup.make_portal_handler(state))
            t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                    html_body = r.read().decode("utf-8")
                    self.assertIn("/api/login", html_body)
                    self.assertIn("管理员登录", html_body)
                    self.assertIn("管理员密码", html_body)
                    self.assertNotIn("???", html_body)
                    self.assertIn("#0000f2", html_body)
                    self.assertIn("#f2f2f2", html_body)
                    self.assertIn("border-radius: 0", html_body)
                    self.assertIn("background: var(--paper)", html_body)
                    self.assertNotIn("invert(", html_body)
                    self.assertNotIn("mix-blend-mode", html_body)
                    self.assertNotIn('content: "fnOS"', html_body)
                    icon = (ROOT / "app/ui/images/icon_64.png").read_bytes()
                    self.assertIn(base64.b64encode(icon).decode("ascii"), html_body)
                    self.assertNotIn("#ffac02", html_body)
                    self.assertIn("Hermes Agent", html_body)
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5)
                self.assertEqual(denied.exception.code, 401)
                cookie_jar = CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cookie_jar))
                login_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/login",
                    data=json.dumps({"username": "admin", "password": "portal-test-password"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with opener.open(login_req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                self.assertTrue(any(c.name == "hermes_portal_session" for c in cookie_jar))
                with opener.open(f"http://127.0.0.1:{port}/", timeout=5) as r:
                    progress = r.read().decode("utf-8")
                    self.assertIn("下载与初始化", progress)
                    self.assertIn("/api/status", progress)
                    self.assertIn("/api/retry", progress)
                    self.assertIn("/api/skip-update", progress)
                    self.assertIn("prefers-reduced-motion", progress)
                    self.assertEqual(progress.count('id="copy"'), 1)
                    self.assertEqual(html_body.split("<style>")[1].split("</style>")[0],
                                     progress.split("<style>")[1].split("</style>")[0])
                with opener.open(f"http://127.0.0.1:{port}/api/status", timeout=5) as r:
                    status_json = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(status_json["mode"], "bootstrap")
                    self.assertEqual(len(status_json["steps"]), 5)
                    self.assertEqual(status_json["log_cursor"], 2)
                    self.assertFalse(status_json["logs_reset"])
                    self.assertNotIn("proxy", status_json)
                    self.assertNotIn("pypi_index", status_json)
                    self.assertTrue(any("测试日志行" in line and "\x1b" not in line for line in status_json["logs"]))
                with opener.open(f"http://127.0.0.1:{port}/api/status?after_log=2", timeout=5) as r:
                    delta = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(delta["logs"], [])
                    self.assertEqual(delta["log_cursor"], 2)
                state.emit("增量测试行")
                with opener.open(f"http://127.0.0.1:{port}/api/status?after_log=2", timeout=5) as r:
                    delta = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(len(delta["logs"]), 1)
                    self.assertIn("增量测试行", delta["logs"][0])
                    self.assertEqual(delta["log_cursor"], 3)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/retry",
                    data=json.dumps({"proxy": "http://127.0.0.1:7890", "channel": "main", "mirror": "huawei", "pypi_index": ""}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                req.add_header("Origin", f"http://127.0.0.1:{port}")
                with opener.open(req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                saved = sup.current_settings()
                self.assertEqual(saved["HERMES_PROXY"], "http://127.0.0.1:7890")
                self.assertEqual(saved["HERMES_CHANNEL"], "main")
                self.assertEqual(saved["HERMES_MIRROR"], "huawei")
                self.assertEqual(saved["HERMES_PYPI_INDEX"], "https://repo.huaweicloud.com/repository/pypi/simple/")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
