"""Linux integration tests. FNOS_TEST_APP points to build_native.sh's output."""
import asyncio
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import ModuleType
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
APP = os.environ.get("FNOS_TEST_APP")


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bridge = module("native_bridge", "app/server/portal_native.py")
lowmem = module("native_lowmem", "app/runtime/lowmem/sitecustomize.py")


class FallbackTests(unittest.TestCase):
    def test_missing_extension_or_changed_upstream(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, HERMES_APP_DIR=root):
            self.assertIsNone(bridge.load_extension())
        mod = ModuleType("agent.models_dev")
        self.assertFalse(bridge.install_catalog(mod, type("Native", (), {"Catalog": object}), lowmem))
        self.assertFalse(hasattr(mod, "_fnos_native"))


@unittest.skipUnless(sys.platform.startswith('linux'), 'watchdog process checks require Linux /proc')
class WatchdogTests(unittest.TestCase):
    def test_gateway_exit_and_stop_clean_group_but_keep_detached_updater(self):
        modes = ['bash', 'bash without setsid'] + (['native'] if APP else [])
        for mode in modes:
            for stopping in (False, True):
                with self.subTest(mode=mode, stopping=stopping), tempfile.TemporaryDirectory() as tmp:
                    self.exercise_watchdog(Path(tmp), mode, stopping)

    def exercise_watchdog(self, root, mode, stopping):
        import signal

        def alive(pid):
            try:
                return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
            except FileNotFoundError:
                return False

        install = root / 'hermes-agent'
        install.mkdir()
        (root / 'server').mkdir()
        (root / 'server/supervisor.py').write_text('pass\n')
        (root / '.gateway-runtime.env').write_text('export HERMES_BIN=./gateway-test\n')
        gateway = install / 'gateway-test'
        gateway.write_text(f'#!{sys.executable}\n' + '''
import os, signal, subprocess, sys, time
from pathlib import Path

same = subprocess.Popen([sys.executable, '-c', 'import signal, time; '
    'from pathlib import Path; signal.signal(signal.SIGTERM, signal.SIG_IGN); '
    'Path("tool-ready").touch(); time.sleep(60)'])
detached = subprocess.Popen(['sleep', '60'], start_new_session=True)
Path('pids.tmp').write_text(f'{same.pid} {detached.pid}')
Path('pids.tmp').rename('pids')
while not Path('tool-ready').exists():
    time.sleep(0.01)
if os.environ['TEST_STOP'] == 'true':
    time.sleep(60)
sys.exit(78)
''')
        gateway.chmod(0o755)
        env = dict(os.environ, TRIM_PKGVAR=str(root), HERMES_APP_DIR=str(root),
                   TEST_STOP=str(stopping).lower())
        if mode == 'native':
            cmd = [str(Path(APP).resolve() / 'runtime/bin/hermes-fnos')]
        else:
            cmd = ['/bin/bash', str(ROOT / 'app/scripts/watchdog.sh')]
            if mode == 'bash without setsid':
                bash_env = root / 'bash-env'
                bash_env.write_text('command() { [[ "$*" == "-v setsid" ]] && return 1; builtin command "$@"; }\n')
                env['BASH_ENV'] = str(bash_env)
        p = subprocess.Popen(cmd, cwd=root, env=env, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        pids = install / 'pids'
        try:
            deadline = time.monotonic() + 5
            while not (install / 'tool-ready').exists() or not pids.exists():
                self.assertIsNone(p.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            if stopping:
                p.terminate()
            self.assertEqual(p.wait(timeout=8), 0 if stopping else 78)
            same, detached = map(int, pids.read_text().split())
            deadline = time.monotonic() + 2
            while alive(same) and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertFalse(alive(same))
            self.assertTrue(alive(detached))
            self.assertFalse((root / 'gateway-child.pid').exists())
        finally:
            if p.poll() is None:
                p.terminate()
                p.wait(timeout=12)
            if pids.exists():
                for pid in map(int, pids.read_text().split()):
                    if alive(pid):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass


@unittest.skipUnless(APP, "build native runtime and set FNOS_TEST_APP")
class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch.dict(os.environ, HERMES_APP_DIR=APP):
            self.native = bridge.load_extension()
        self.assertIsNotNone(self.native)

    def registry(self, path):
        mod = ModuleType("agent.models_dev")
        mod._models_dev_fetch_lock = threading.Lock()
        mod._models_dev_cache = {}
        mod._get_cache_path = lambda: path
        mod._validate_registry = lambda data: isinstance(data, dict) and bool(data)
        mod._load_disk_cache = lambda: {"fallback": path.read_text()}

        def fetch(force_refresh=False, *, allow_network=True):
            if not mod._models_dev_cache:
                mod._models_dev_cache = mod._load_disk_cache()
            return mod._models_dev_cache

        def commit(data, *, etag="", where):
            if where == "save":
                path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
            mod._models_dev_cache = data

        def entries(models, model, *, suffix_fallback=True, provider=""):
            for mid, value in models.items():
                if mid.lower() == model.lower() and isinstance(value, dict):
                    yield mid, value

        mod.fetch_models_dev = fetch
        mod._commit_registry = commit
        mod._iter_model_entries = entries
        modules = patch.dict(sys.modules, {mod.__name__: mod})
        modules.start()
        self.addCleanup(modules.stop)
        self.assertTrue(bridge.install_catalog(mod, self.native, lowmem))
        return mod

    def test_catalog_roundtrip_replacement_and_failed_write(self):
        path = self.root / "catalog.json"
        data = {"one": {"env": ["A"], "models": {"B": {"name": "雪"}, "a": {}}}, "two": {}}
        path.write_text(json.dumps(data), encoding="utf-8-sig")
        mod = self.registry(path)
        result = mod.fetch_models_dev(allow_network=False)
        self.assertIsInstance(result, bridge._Registry)
        self.assertEqual(json.loads(json.dumps(result)), data)
        models = result["one"]["models"]
        self.assertEqual(dict(models), data["one"]["models"])
        self.assertEqual(list(models), ["B", "a"])
        self.assertEqual(list(mod._iter_model_entries(models, "b")), [("B", {"name": "雪"})])
        new = self.root / "new"
        new.write_text('{"updated":{}}')
        new.replace(path)
        self.assertEqual(mod.fetch_models_dev(), {"updated": {}})
        self.assertEqual(models["B"], {"name": "雪"})
        mod._commit_registry(data, where="failed")
        self.assertIs(mod.fetch_models_dev(), data)
        mod._commit_registry(data, where="save")
        self.assertIsInstance(mod.fetch_models_dev(), bridge._Registry)
        mod._fnos_last_access = time.monotonic() - 2
        self.assertTrue(lowmem.evict_idle_models_dev_cache(1))
        self.assertEqual(mod.fetch_models_dev(), data)
        path.write_text("{")
        self.assertEqual(mod.fetch_models_dev(), {"fallback": "{"})

    def test_catalog_misses_scoped_to_snapshot_and_diagnostics(self):
        path = self.root / "catalog.json"
        path.write_text('{"a":{"models":{}},"b":{"models":{"private-id":{}}}}')
        with patch.object(bridge, "_reported", set()), patch.object(sys, "stderr", io.StringIO()) as log:
            mod = self.registry(path)
            rows = mod.fetch_models_dev()
            lookup = mod._iter_model_entries
            with patch.object(bridge, "_ModelKeys", wraps=bridge._ModelKeys) as scans:
                for _ in range(3):
                    self.assertEqual(list(lookup(rows["a"]["models"], "private-id")), [])
                self.assertEqual(scans.call_count, 1)
                list(lookup(rows["a"]["models"], "private-id", suffix_fallback=False))
                list(lookup(rows["a"]["models"], "private-id", provider="other"))
                self.assertEqual(scans.call_count, 3)
            self.assertNotIn("native lookup hit", log.getvalue())
            self.assertEqual(list(lookup(rows["b"]["models"], "private-id")), [("private-id", {})])
            mod._commit_registry({"a": {"models": {"private-id": {}}}}, where="save")
            new = mod.fetch_models_dev()["a"]["models"]
            self.assertEqual(list(lookup(new, "private-id")), [("private-id", {})])
            self.assertEqual(log.getvalue().count("native lookup hit"), 1)
            self.assertNotIn("private-id", log.getvalue())

    def test_native_static_http_semantics_and_passthrough(self):
        perf = module("native_perf", "app/server/portal_perf.py")
        perf._native_asset = self.native.Asset
        dist = self.root / "assets"
        dist.mkdir()
        js = dist / "main.js"
        js.write_bytes(b"hello")
        gz = dist / "main.js.gz"
        body = gzip.compress(js.read_bytes())
        gz.write_bytes(body)
        forwarded = []

        async def app(scope, receive, send):
            forwarded.append(scope["path"])
        middleware = perf.FnOSWebPerfMiddleware(app)
        middleware._web_dist = lambda: self.root

        async def request(method="GET", extra=(), path="/assets/main.js", kind="http"):
            messages = []
            async def send(message):
                messages.append(message)
            await middleware({"type": kind, "method": method, "path": path,
                              "headers": [(b"accept-encoding", b"gzip"), *extra]}, None, send)
            return messages

        response = asyncio.run(request())
        headers = dict(response[0]["headers"])
        self.assertEqual(response[1]["body"], body)
        self.assertEqual(headers[b"content-encoding"], b"gzip")
        self.assertEqual(asyncio.run(request("HEAD"))[1]["body"], b"")
        self.assertEqual(asyncio.run(request(extra=[(b"if-none-match", headers[b"etag"])]))[0]["status"], 304)
        perf._STATIC_MEM_SINGLE_MAX_BYTES = 1
        middleware._asset_cache = perf._HotAssetCache(0, 0)
        self.assertEqual(asyncio.run(request())[1]["body"], body)
        asyncio.run(request(kind="websocket", path="/ws"))
        asyncio.run(request(path="/auth/login"))
        asyncio.run(request(extra=[(b"range", b"bytes=1-2")]))
        os.utime(gz, (1, 1))
        asyncio.run(request())
        self.assertEqual(forwarded, ["/ws", "/auth/login", "/assets/main.js", "/assets/main.js"])
        self.assertIsNone(self.native.Asset.resolve(self.root, "assets/../assets/main.js"))

    def launcher(self, script):
        (self.root / "server").mkdir()
        (self.root / "hermes-agent").mkdir(exist_ok=True)
        (self.root / "server/supervisor.py").write_text(
            'import sys\nfrom pathlib import Path\nassert sys.argv[1:] == ["--prepare"]\n'
            'with Path("starts").open("a") as f: f.write("1")\n'
            'Path(".gateway-runtime.env").write_text("export HERMES_BIN=./gateway-test\\n")\n')
        child = self.root / "hermes-agent/gateway-test"
        child.write_text("#!/bin/bash\n" + script)
        child.chmod(0o755)
        process = subprocess.Popen([str(Path(APP).resolve() / "runtime/bin/hermes-fnos")],
                                   cwd=self.root, env=dict(os.environ, TRIM_PKGVAR=str(self.root),
                                                          HERMES_APP_DIR=str(self.root)))
        def cleanup():
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=12)
        self.addCleanup(cleanup)
        return process

    def test_restart_sync_and_config_refusal(self):
        p = self.launcher('[[ "$*" == "gateway run --replace" ]] || exit 2\n'
                          '[[ -e once ]] && exit 78\ntouch once\nexit 1\n')
        self.assertEqual(p.wait(timeout=8), 78)
        self.assertEqual((self.root / "starts").read_text(), "11")
        self.assertFalse((self.root / "gateway-child.pid").exists())

    def test_locked_update_blocks_prepare_until_release(self):
        import fcntl
        install = self.root / "hermes-agent"
        install.mkdir()
        with (install / ".hermes-update.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = self.launcher("exit 78\n")
            with self.assertRaises(subprocess.TimeoutExpired):
                p.wait(timeout=0.3)
            self.assertFalse((self.root / "starts").exists())
        self.assertEqual(p.wait(timeout=5), 78)

    def test_stop_signals_group_and_removes_pid(self):
        p = self.launcher('sleep 60 &\ntrap "touch stopped; exit 0" TERM\ntouch ready\nwait\n')
        deadline = time.monotonic() + 5
        while not (self.root / "hermes-agent/ready").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.02)
        pidfile = self.root / "gateway-child.pid"
        self.assertTrue(pidfile.exists())
        p.terminate()
        self.assertEqual(p.wait(timeout=5), 0)
        self.assertTrue((self.root / "hermes-agent/stopped").exists())
        self.assertFalse(pidfile.exists())
