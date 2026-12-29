#!/usr/bin/env python3
"""Unit tests for app/server/portal_perf.py and supervisor precompression."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from contextvars import ContextVar
import gzip
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
PERF_PATH = ROOT / "app" / "server" / "portal_perf.py"
SUPERVISOR_PATH = ROOT / "app" / "server" / "supervisor.py"
LOWMEM_PATH = ROOT / "app" / "runtime" / "lowmem" / "sitecustomize.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


async def call_asgi(app, method: str, path: str, headers: list[tuple[bytes, bytes]] | None = None):
    path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query.encode("ascii"),
        "headers": headers or [],
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    hdrs = {k.lower(): v for k, v in start.get("headers", [])}
    return start["status"], hdrs, body


class TestPerfLoading(unittest.TestCase):
    def test_source_imports_keep_independent_state_without_modifying_sys_path(self):
        original = sys.path.copy()
        first = load_module("_hermes_fnos_perf", PERF_PATH)
        second = load_module("another_perf", PERF_PATH)
        self.assertEqual(sys.path, original)
        self.assertIsNot(first._models, second._models)
        self.assertIsNot(first._hooks, second._hooks)

    def test_isolated_pth_only_patches_gateway_on_first_upstream_import(self):
        with tempfile.TemporaryDirectory() as td:
            site = Path(td)
            for suffix in ("", "_hooks", "_http", "_models"):
                shutil.copyfile(PERF_PATH.with_name(f"portal_perf{suffix}.py"),
                                site / f"_hermes_fnos_perf{suffix}.py")
            (site / "_hermes_fnos_perf.pth").write_text(
                "import _hermes_fnos_perf; _hermes_fnos_perf.install_gateway_perf()\n", encoding="utf-8")
            upstream = site / "hermes_cli"
            upstream.mkdir()
            (upstream / "web_server_lifecycle.py").write_text(
                "from types import SimpleNamespace\n"
                "def build_listener_server():\n"
                "    return SimpleNamespace(timeout_keep_alive=5), None\n", encoding="utf-8")
            check = '''
import site, sys
site.addsitedir(sys.argv[1])
site.addsitedir(sys.argv[1])
perf = sys.modules["_hermes_fnos_perf"]
gateway = sys.argv[2] == "gateway"
assert sum(isinstance(f, perf._LazyPerfFinder) for f in sys.meta_path) == int(gateway)
assert "hermes_cli" not in sys.modules
from hermes_cli.web_server_lifecycle import build_listener_server
assert build_listener_server()[0].timeout_keep_alive == (71 if gateway else 5)
'''
            env = dict(os.environ, HERMES_FNOS_WEB_PERF="1", HERMES_FNOS_UVLOOP="0", HERMES_FNOS_KEEPALIVE_S="71")
            for command in ("gateway", "config"):
                with self.subTest(command=command):
                    result = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", check, td, command],
                                            env=env, capture_output=True, text=True, timeout=15)
                    self.assertEqual(result.returncode, 0, result.stderr)


class TestPortalPerf(unittest.TestCase):
    def test_precompress_webapp_dist_and_idempotency(self) -> None:
        sup = load_module("hermes_fnos_sup_perf_test", SUPERVISOR_PATH)
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td) / "dist-webapp"
            assets = dist / "assets"
            assets.mkdir(parents=True)
            js_file = assets / "index-abc123.js"
            js_content = ("console.log('hermes-agent-fnos-test-bundle');\n" * 120).encode("utf-8")
            js_file.write_bytes(js_content)
            fonts = dist / "fonts"
            fonts.mkdir(parents=True)
            font_file = fonts / "MonaSans.ttf"
            font_content = (b"OTTO-FONT-PAYLOAD-0123456789" * 120)
            font_file.write_bytes(font_content)
            small_js = assets / "tiny.js"
            small_js.write_bytes(b"export const x = 1;\n")
            png_file = assets / "logo.png"
            png_file.write_bytes(b"\x89PNG\r\n\x1a\n" + os_urandom_like(4096))

            created = sup.precompress_webapp_dist(dist, lambda _m: None)
            self.assertEqual(created, 2)
            gz_path = assets / "index-abc123.js.gz"
            font_gz = fonts / "MonaSans.ttf.gz"
            self.assertTrue(gz_path.is_file())
            self.assertTrue(font_gz.is_file())
            self.assertEqual(gzip.decompress(gz_path.read_bytes()), js_content)
            self.assertEqual(gzip.decompress(font_gz.read_bytes()), font_content)
            self.assertFalse((assets / "tiny.js.gz").exists())
            self.assertFalse((assets / "logo.png.gz").exists())

            # Second run must be a no-op because .gz is already up-to-date.
            self.assertEqual(sup.precompress_webapp_dist(dist, lambda _m: None), 0)

    @unittest.skipUnless(shutil.which("node"), "requires Node for the browser bridge test")
    def test_browser_display_guard_filters_only_the_webapp_stub(self):
        sup = load_module("fnos_display_test", SUPERVISOR_PATH)
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td)
            page = dist / "index.html"
            page.write_text('<html><head><script id="hermes-fnos-i18n-guard"></script></head></html>')
            self.assertTrue(sup.patch_webapp_notranslate(dist))
            self.assertFalse(sup.patch_webapp_notranslate(dist))
            html = page.read_text()
            self.assertEqual(html.count(sup._BROWSER_DISPLAY_MARKER), 1)
            script = html.split(sup._BROWSER_DISPLAY_MARKER + '>', 1)[1].split('</script>', 1)[0]
        subprocess.run(['node', '-e', '''
const assert = require('assert').strict;
const root = { dataset: {} };
const document = {documentElement: root}, window = {};
let changed, stopped = false;
class MutationObserver {
  constructor(fn) { changed = fn; }
  observe(target, options) {
    assert.equal(target, root);
    assert.deepEqual(options.attributeFilter, ['data-hermes-desktop-host']);
  }
  disconnect() { stopped = true; }
}
''' + script + '''
(async () => {
  const original = async function() { return this.reason; };
  const bridge = window.hermesDesktop = {getRemoteDisplayReason: original,
    reason: 'Browser-hosted Desktop uses this server as its backend'};
  root.dataset.hermesDesktopHost = 'electron'; changed();
  assert.equal(bridge.getRemoteDisplayReason, original);
  root.dataset.hermesDesktopHost = 'browser'; changed();
  assert.ok(stopped);
  assert.equal(await bridge.getRemoteDisplayReason(), null);
  bridge.reason = 'Remote Desktop Protocol';
  assert.equal(await bridge.getRemoteDisplayReason(), bridge.reason);
})().catch(err => { console.error(err); process.exitCode = 1; });
'''], check=True, timeout=10)

    def test_patch_webapp_modulepreload_injection_and_refresh(self) -> None:
        sup = load_module("hermes_fnos_sup_preload_test", SUPERVISOR_PATH)
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td) / "dist-webapp"
            assets = dist / "assets"
            assets.mkdir(parents=True)
            for fname in (
                "entry-111.js",
                "main-aaa.js",
                "browser-transport-bbb.js",
                "vendor-react-ccc.js",
                "sdk-ddd.js",
                "settings-general-eee.js",
            ):
                (assets / fname).write_text("export {};\n", encoding="utf-8")
            index_html = dist / "index.html"
            index_html.write_text(
                '<!doctype html><html><head><script type="module" src="./assets/entry-111.js"></script>\n  </head><body></body></html>',
                encoding="utf-8",
            )

            self.assertTrue(sup.patch_webapp_notranslate(dist))
            html = index_html.read_text(encoding="utf-8")
            self.assertIn('href="./assets/main-aaa.js"', html)
            self.assertIn('href="./assets/browser-transport-bbb.js"', html)
            self.assertIn('href="./assets/vendor-react-ccc.js"', html)
            self.assertIn('href="./assets/sdk-ddd.js"', html)
            # Settings chunk should be low-priority idle prefetch, NOT high-priority modulepreload
            self.assertIn('rel="prefetch" as="script" crossorigin href="./assets/settings-general-eee.js"', html)
            self.assertNotIn('rel="modulepreload" crossorigin href="./assets/settings-general-eee.js"', html)
            # Second call is idempotent
            self.assertFalse(sup.patch_webapp_notranslate(dist))

            # Simulate hermes update replacing asset hashes: stale preload links must refresh cleanly
            (assets / "main-aaa.js").unlink()
            (assets / "main-zzz.js").write_text("export {};\n", encoding="utf-8")
            self.assertTrue(sup.patch_webapp_notranslate(dist))
            html2 = index_html.read_text(encoding="utf-8")
            self.assertNotIn("main-aaa.js", html2)
            self.assertIn('href="./assets/main-zzz.js"', html2)

    def test_middleware_precompressed_cache_dynamic_gzip_and_sse_bypass(self) -> None:
        perf = load_module("hermes_fnos_perf_test", PERF_PATH)
        sup = load_module("hermes_fnos_sup_perf_test2", SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as td:
            dist = Path(td) / "dist-webapp"
            assets = dist / "assets"
            assets.mkdir(parents=True)
            js_payload = ("window.__HERMES_TEST__ = 'fast-load';\n" * 100).encode("utf-8")
            css_payload = ("body { background: url(/fonts/a.woff2); color: #1a1a1a; }\n" * 80).encode("utf-8")
            (assets / "main-123.js").write_bytes(js_payload)
            (assets / "main-123.css").write_bytes(css_payload)
            fonts = dist / "fonts"
            fonts.mkdir(parents=True)
            font_payload = b"OTTO-MONASANS-DATA" * 120
            (fonts / "MonaSans.ttf").write_bytes(font_payload)
            sup.precompress_webapp_dist(dist, lambda _m: None)

            fake_fastapi = types.SimpleNamespace(state=types.SimpleNamespace(web_dist=dist))
            backend_calls: list[str] = []

            async def inner_app(scope, receive, send):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.accept"})
                    return
                path = scope["path"]
                backend_calls.append(path)
                if path == "/assets/main-123.css":
                    rewritten = css_payload.replace(b"/fonts/", b"/hermes/fonts/")
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/css; charset=utf-8")],
                    })
                    await send({"type": "http.response.body", "body": rewritten, "more_body": False})
                elif path == "/ds-assets/filler-bg0.jpg":
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"image/jpeg")],
                    })
                    await send({"type": "http.response.body", "body": b"\xff\xd8\xff" * 800, "more_body": False})
                elif path == "/notification-worker.js":
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [
                            (b"content-type", b"text/javascript"),
                            (b"cache-control", b"no-store, no-cache, must-revalidate"),
                        ],
                    })
                    await send({"type": "http.response.body", "body": b"self.addEventListener('push',()=>{});", "more_body": False})
                elif path == "/api/analytics/usage":
                    payload = ('{"rows":[' + ",".join(f'{{"id":"r-{i}"}}' for i in range(120)) + "]}").encode("utf-8")
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"application/json")],
                    })
                    await send({"type": "http.response.body", "body": payload[:500], "more_body": True})
                    await send({"type": "http.response.body", "body": payload[500:], "more_body": False})
                elif path == "/api/chat/stream":
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
                    })
                    await send({"type": "http.response.body", "body": b"data: hello\n\n" * 200, "more_body": False})
                elif path == "/api/tiny":
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"application/json")],
                    })
                    await send({"type": "http.response.body", "body": b'{"ok":true}', "more_body": False})
                else:
                    await send({"type": "http.response.start", "status": 401, "headers": []})
                    await send({"type": "http.response.body", "body": b"unauthorized", "more_body": False})

            mw = perf.FnOSWebPerfMiddleware(inner_app, fastapi_app=fake_fastapi)

            # 1. Precompressed JS served directly without calling inner_app + supports 304 ETag
            status, hdrs, body = asyncio.run(call_asgi(mw, "GET", "/assets/main-123.js", [(b"accept-encoding", b"gzip, deflate")]))
            self.assertEqual(status, 200)
            self.assertEqual(hdrs[b"content-encoding"], b"gzip")
            self.assertIn(b"immutable", hdrs[b"cache-control"])
            self.assertEqual(gzip.decompress(body), js_payload)
            self.assertNotIn("/assets/main-123.js", backend_calls)

            status304, _, body304 = asyncio.run(
                call_asgi(mw, "GET", "/assets/main-123.js", [(b"accept-encoding", b"gzip"), (b"if-none-match", hdrs[b"etag"])])
            )
            self.assertEqual(status304, 304)
            self.assertEqual(body304, b"")

            # 1b. Precompressed font under /fonts/ served directly with 7-day cache (not immutable)
            status_f, hdrs_f, body_f = asyncio.run(
                call_asgi(mw, "GET", "/fonts/MonaSans.ttf", [(b"accept-encoding", b"gzip")])
            )
            self.assertEqual(status_f, 200)
            self.assertEqual(hdrs_f[b"content-encoding"], b"gzip")
            self.assertEqual(hdrs_f[b"cache-control"], b"public, max-age=604800")
            self.assertEqual(gzip.decompress(body_f), font_payload)
            self.assertNotIn("/fonts/MonaSans.ttf", backend_calls)

            # 1c. Hot asset memory LRU hit avoids re-opening disk after first read
            gz_js = (assets / "main-123.js.gz").resolve()
            st_js = gz_js.stat()
            self.assertIsNotNone(mw._asset_cache.get(gz_js, st_js.st_mtime_ns, st_js.st_size))

            # 2. CSS with X-Forwarded-Prefix must go through inner_app (prefix rewrite) AND still get dynamic GZip
            status, hdrs, body = asyncio.run(
                call_asgi(mw, "GET", "/assets/main-123.css", [(b"accept-encoding", b"gzip"), (b"x-forwarded-prefix", b"/hermes")])
            )
            self.assertEqual(status, 200)
            self.assertIn("/assets/main-123.css", backend_calls)
            self.assertEqual(hdrs[b"content-encoding"], b"gzip")
            self.assertIn(b"/hermes/fonts/", gzip.decompress(body))

            # 3. Large static images get 7-day Cache-Control without GZip; notification-worker keeps no-store
            status, hdrs, _ = asyncio.run(call_asgi(mw, "GET", "/ds-assets/filler-bg0.jpg", [(b"accept-encoding", b"gzip")]))
            self.assertEqual(status, 200)
            self.assertEqual(hdrs[b"cache-control"], b"public, max-age=604800")
            self.assertNotIn(b"content-encoding", hdrs)

            status, hdrs, _ = asyncio.run(call_asgi(mw, "GET", "/notification-worker.js", [(b"accept-encoding", b"gzip")]))
            self.assertEqual(status, 200)
            self.assertIn(b"no-store", hdrs[b"cache-control"])

            # 4. Multi-chunk uncached API JSON >= 1024 B gets streamed GZip; tiny JSON stays uncompressed
            status, hdrs, body = asyncio.run(call_asgi(mw, "GET", "/api/analytics/usage", [(b"accept-encoding", b"gzip")]))
            self.assertEqual(status, 200)
            self.assertEqual(hdrs[b"content-encoding"], b"gzip")
            self.assertIn(b"Accept-Encoding", hdrs[b"vary"])
            self.assertIn(b'"id":"r-119"', gzip.decompress(body))

            status, hdrs, body = asyncio.run(call_asgi(mw, "GET", "/api/tiny", [(b"accept-encoding", b"gzip")]))
            self.assertEqual(status, 200)
            self.assertNotIn(b"content-encoding", hdrs)
            self.assertEqual(body, b'{"ok":true}')

            # 5. SSE event-stream must NEVER be compressed or buffered
            status, hdrs, body = asyncio.run(call_asgi(mw, "GET", "/api/chat/stream", [(b"accept-encoding", b"gzip")]))
            self.assertEqual(status, 200)
            self.assertNotIn(b"content-encoding", hdrs)
            self.assertTrue(body.startswith(b"data: hello\n\n"))

            # 6. Auth-protected routes remain protected (401 untouched)
            status, hdrs, _ = asyncio.run(call_asgi(mw, "GET", "/api/secret", [(b"accept-encoding", b"gzip")]))
            self.assertEqual(status, 401)
            self.assertNotIn(b"content-encoding", hdrs)

            # 7. WebSocket scopes pass straight through
            ws_msgs = []
            async def run_ws():
                await mw({"type": "websocket", "path": "/api/ws"}, lambda: None, lambda m: ws_msgs.append(m) or asyncio.sleep(0))
            asyncio.run(run_ws())
            self.assertEqual(ws_msgs, [{"type": "websocket.accept"}])

    def test_status_singleflight_ttl_cache_auth_isolation_and_invalidation(self) -> None:
        perf = load_module("hermes_fnos_perf_status_test", PERF_PATH)
        calls: list[bytes] = []

        async def inner_app(scope, receive, send):
            hdrs = dict((k.lower(), v) for k, v in scope.get("headers") or [])
            cookie = hdrs.get(b"cookie", b"")
            if scope["method"] == "POST":
                await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": b'{"saved":true}', "more_body": False})
                return
            calls.append(cookie)
            await asyncio.sleep(0.05)
            payload = (f'{{"auth":"{cookie.decode()}","pad":"' + ("x" * 1200) + '"}').encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            })
            await send({"type": "http.response.body", "body": payload, "more_body": False})

        mw = perf.FnOSWebPerfMiddleware(inner_app)

        async def scenario():
            # Three concurrent /api/status polls with same cookie coalesce into ONE backend call.
            r1, r2, r3 = await asyncio.gather(
                call_asgi(mw, "GET", "/api/status", [(b"cookie", b"sid=alice"), (b"accept-encoding", b"gzip")]),
                call_asgi(mw, "GET", "/api/status", [(b"cookie", b"sid=alice"), (b"accept-encoding", b"gzip")]),
                call_asgi(mw, "GET", "/api/status", [(b"cookie", b"sid=alice"), (b"accept-encoding", b"gzip")]),
            )
            self.assertEqual(len(calls), 1)
            for st, hdrs, body in (r1, r2, r3):
                self.assertEqual(st, 200)
                self.assertEqual(hdrs[b"content-encoding"], b"gzip")
                self.assertIn(b'"auth":"sid=alice"', gzip.decompress(body))

            # Signed-out caller MUST NOT receive Alice's cached status response.
            st_anon, _, body_anon = await call_asgi(mw, "GET", "/api/status", [(b"accept-encoding", b"gzip")])
            self.assertEqual(st_anon, 200)
            self.assertIn(b'"auth":""', gzip.decompress(body_anon))
            self.assertEqual(len(calls), 2)

            # Mutating API request invalidates cached /api/status immediately.
            await call_asgi(mw, "POST", "/api/config", [(b"cookie", b"sid=alice")])
            await call_asgi(mw, "GET", "/api/status", [(b"cookie", b"sid=alice")])
            self.assertEqual(len(calls), 3)

        asyncio.run(scenario())

    def test_boot_api_cache_config_mtime_and_set_cookie_bypass(self) -> None:
        perf = load_module("hermes_fnos_perf_boot_test", PERF_PATH)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cfg = home / "config.yaml"
            cfg.write_text("display:\n  language: zh\n", encoding="utf-8")
            old_home = os.environ.get("HERMES_HOME")
            os.environ["HERMES_HOME"] = str(home)
            try:
                calls: list[str] = []

                async def inner_app(scope, receive, send):
                    path = scope["path"]
                    calls.append(path)
                    headers = [(b"content-type", b"application/json")]
                    if path == "/api/ui-preferences" and b"rotate=1" in scope.get("query_string", b""):
                        headers.append((b"set-cookie", b"sid=new; HttpOnly"))
                    body = (f'{{"path":"{path}","n":{len(calls)},"pad":"' + ("z" * 1200) + '"}').encode("utf-8")
                    await send({"type": "http.response.start", "status": 200, "headers": headers})
                    await send({"type": "http.response.body", "body": body, "more_body": False})

                mw = perf.FnOSWebPerfMiddleware(inner_app)

                async def scenario():
                    # /api/config cached with pre-gzipped payload
                    st1, h1, b1 = await call_asgi(mw, "GET", "/api/config", [(b"accept-encoding", b"gzip")])
                    st2, h2, b2 = await call_asgi(mw, "GET", "/api/config", [(b"accept-encoding", b"gzip")])
                    self.assertEqual((st1, st2), (200, 200))
                    self.assertEqual(h1[b"content-encoding"], b"gzip")
                    self.assertEqual(b1, b2)
                    self.assertEqual(calls.count("/api/config"), 1)

                    # Direct out-of-band edit to config.yaml invalidates /api/config cache immediately
                    time.sleep(0.02)
                    cfg.write_text("display:\n  language: en\n", encoding="utf-8")
                    await call_asgi(mw, "GET", "/api/config", [(b"accept-encoding", b"gzip")])
                    self.assertEqual(calls.count("/api/config"), 2)

                    # Responses containing Set-Cookie must NEVER be cached
                    scope_rot = {
                        "type": "http",
                        "http_version": "1.1",
                        "method": "GET",
                        "path": "/api/ui-preferences",
                        "raw_path": b"/api/ui-preferences",
                        "query_string": b"rotate=1",
                        "headers": [(b"accept-encoding", b"gzip")],
                    }
                    for _ in range(2):
                        sent = []
                        await mw(scope_rot, lambda: None, lambda m: sent.append(m) or asyncio.sleep(0))
                    self.assertEqual(calls.count("/api/ui-preferences"), 2)

                asyncio.run(scenario())
            finally:
                if old_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_home

    def test_headless_browser_scan_shortcircuit_and_uvicorn_tuning(self) -> None:
        perf = load_module("hermes_fnos_perf_hooks_test", PERF_PATH)

        # 1. Headless short-circuit returns "no_default_browser" with 0 calls to original scanner
        scan_calls = 0

        def fake_scanner():
            nonlocal scan_calls
            scan_calls += 1
            return "no_default_browser"

        fake_status_mod = types.ModuleType("hermes_cli.web_routers.status")
        fake_status_mod.real_profile_blocker = fake_scanner
        fake_bc_mod = types.ModuleType("hermes_cli.browser_connect")
        fake_bc_mod.real_profile_blocker = fake_scanner
        saved_mods = {
            k: sys.modules.get(k)
            for k in ("hermes_cli.web_routers.status", "hermes_cli.browser_connect")
        }
        old_env = {k: os.environ.get(k) for k in ("HERMES_FNOS_BROWSER_SCAN", "DISPLAY", "WAYLAND_DISPLAY", "HERMES_FNOS_WS_DEFLATE", "HERMES_FNOS_KEEPALIVE_S")}
        try:
            sys.modules["hermes_cli.web_routers.status"] = fake_status_mod
            sys.modules["hermes_cli.browser_connect"] = fake_bc_mod
            for k in ("HERMES_FNOS_BROWSER_SCAN", "DISPLAY", "WAYLAND_DISPLAY"):
                os.environ.pop(k, None)

            perf._patch_status_helpers()
            self.assertEqual(fake_status_mod.real_profile_blocker(), "no_default_browser")
            self.assertEqual(fake_bc_mod.real_profile_blocker(), "no_default_browser")
            self.assertEqual(scan_calls, 0)

            # 2. Uvicorn listener builder tuning disables ws_per_message_deflate and sets keepalive=60
            fake_lc_mod = types.ModuleType("hermes_cli.web_server_lifecycle")

            def fake_build_listener(*_args, **_kwargs):
                cfg = types.SimpleNamespace(ws_per_message_deflate=True, timeout_keep_alive=5)
                return cfg, object()

            fake_lc_mod.build_listener_server = fake_build_listener
            os.environ.pop("HERMES_FNOS_WS_DEFLATE", None)
            os.environ.pop("HERMES_FNOS_KEEPALIVE_S", None)
            self.assertTrue(perf._patch_uvicorn_builder(fake_lc_mod, "build_listener_server"))
            cfg_tuned, _ = fake_lc_mod.build_listener_server()
            self.assertFalse(cfg_tuned.ws_per_message_deflate)
            self.assertEqual(cfg_tuned.timeout_keep_alive, 60)

            # Explicit HERMES_FNOS_WS_DEFLATE=1 preserves deflate for slow WAN users
            os.environ["HERMES_FNOS_WS_DEFLATE"] = "1"
            cfg_wan, _ = fake_lc_mod.build_listener_server()
            self.assertTrue(cfg_wan.ws_per_message_deflate)
        finally:
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_model_settings_cache_refresh_bypass_and_auth_mtime(self) -> None:
        perf = load_module("hermes_fnos_perf_models_test", PERF_PATH)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            auth_file = home / "auth.json"
            auth_file.write_text('{"v":1}\n', encoding="utf-8")
            old_home = os.environ.get("HERMES_HOME")
            os.environ["HERMES_HOME"] = str(home)
            try:
                calls: list[tuple[str, bytes]] = []

                async def inner_app(scope, receive, send):
                    path = scope["path"]
                    qs = bytes(scope.get("query_string") or b"")
                    calls.append((path, qs))
                    payload = (f'{{"path":"{path}","n":{len(calls)},"pad":"' + ("m" * 1400) + '"}').encode("utf-8")
                    await send({
                        "type": "http.response.start",
                        "status": 200,
                        "headers": [(b"content-type", b"application/json")],
                    })
                    await send({"type": "http.response.body", "body": payload, "more_body": False})

                mw = perf.FnOSWebPerfMiddleware(inner_app)

                async def scenario():
                    # 1. /api/model/options caches compact gzip bytes & serves both gzip and plain callers
                    st1, h1, b1 = await call_asgi(mw, "GET", "/api/model/options", [(b"accept-encoding", b"gzip")])
                    st2, h2, b2 = await call_asgi(mw, "GET", "/api/model/options", [])
                    self.assertEqual((st1, st2), (200, 200))
                    self.assertEqual(h1[b"content-encoding"], b"gzip")
                    self.assertNotIn(b"content-encoding", h2)
                    self.assertEqual(gzip.decompress(b1), b2)
                    self.assertEqual(sum(1 for p, _ in calls if p == "/api/model/options"), 1)

                    # 2. Explicit ?refresh=1 busts cache and executes live backend
                    scope_refresh = {
                        "type": "http",
                        "http_version": "1.1",
                        "method": "GET",
                        "path": "/api/model/options",
                        "raw_path": b"/api/model/options",
                        "query_string": b"explicit_only=1&refresh=1",
                        "headers": [(b"accept-encoding", b"gzip")],
                    }
                    sent = []
                    await mw(scope_refresh, lambda: None, lambda m: sent.append(m) or asyncio.sleep(0))
                    self.assertEqual(sum(1 for p, _ in calls if p == "/api/model/options"), 2)
                    # Previous cached /api/model/options entry was also invalidated
                    await call_asgi(mw, "GET", "/api/model/options", [(b"accept-encoding", b"gzip")])
                    self.assertEqual(sum(1 for p, _ in calls if p == "/api/model/options"), 3)

                    # 3. /api/providers/oauth invalidates immediately when auth.json mtime changes
                    await call_asgi(mw, "GET", "/api/providers/oauth", [(b"accept-encoding", b"gzip")])
                    await call_asgi(mw, "GET", "/api/providers/oauth", [(b"accept-encoding", b"gzip")])
                    self.assertEqual(sum(1 for p, _ in calls if p == "/api/providers/oauth"), 1)
                    time.sleep(0.02)
                    auth_file.write_text('{"v":2}\n', encoding="utf-8")
                    await call_asgi(mw, "GET", "/api/providers/oauth", [(b"accept-encoding", b"gzip")])
                    self.assertEqual(sum(1 for p, _ in calls if p == "/api/providers/oauth"), 2)

                asyncio.run(scenario())
            finally:
                if old_home is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_home

    def test_model_info_probe_cache_openapi_trim_and_lowmem_eviction(self) -> None:
        perf = load_module("hermes_fnos_perf_mem_test", PERF_PATH)
        lowmem = load_module("hermes_fnos_lowmem_test", LOWMEM_PATH)
        import threading

        # 1. Model info probe budget tightened to 2.0s and memoized
        probe_calls = 0
        fake_models_mod = types.ModuleType("hermes_cli.web_routers.models")
        fake_models_mod._MODEL_INFO_PROBE_BUDGET_S = 5.0

        def fake_probe(model, model_cfg, base_url, provider, profile=None):
            nonlocal probe_calls
            probe_calls += 1
            return 200000

        fake_models_mod._bounded_context_length_probe = fake_probe

        # 2. Fake agent.models_dev for idle eviction test
        fake_mdev = types.ModuleType("agent.models_dev")
        fake_mdev._models_dev_cache = {"openai": {"models": {"gpt-5": {}}}}
        fake_mdev._models_dev_cache_time = time.time()
        fake_mdev._models_dev_refresh_in_flight = False
        fake_mdev._models_dev_fetch_lock = threading.Lock()
        fake_mdev.fetch_models_dev = lambda *a, **kw: fake_mdev._models_dev_cache

        saved_mods = {
            k: sys.modules.get(k) for k in ("hermes_cli.web_routers.models", "agent.models_dev")
        }
        try:
            sys.modules["hermes_cli.web_routers.models"] = fake_models_mod
            sys.modules["agent.models_dev"] = fake_mdev

            perf._patch_model_info_probe()
            self.assertEqual(fake_models_mod._MODEL_INFO_PROBE_BUDGET_S, 2.0)
            self.assertEqual(fake_models_mod._bounded_context_length_probe("gpt-5", {}, "https://api.example", "openai"), 200000)
            self.assertEqual(fake_models_mod._bounded_context_length_probe("gpt-5", {}, "https://api.example", "openai"), 200000)
            self.assertEqual(probe_calls, 1)

            # FastAPI OpenAPI schema trimming
            fake_app = types.SimpleNamespace(
                openapi_url="/openapi.json",
                docs_url="/docs",
                redoc_url="/redoc",
                openapi_schema={"paths": {}},
            )
            perf._trim_fastapi_openapi(fake_app)
            self.assertIsNone(fake_app.openapi_url)
            self.assertIsNone(fake_app.docs_url)
            self.assertIsNone(fake_app.redoc_url)
            self.assertIsNone(fake_app.openapi_schema)

            # models_dev idle eviction: instruments first, skips when fresh, skips when refresh in flight, evicts when idle
            self.assertFalse(lowmem.evict_idle_models_dev_cache(60.0))
            fake_mdev.fetch_models_dev()
            self.assertFalse(lowmem.evict_idle_models_dev_cache(60.0))
            fake_mdev._fnos_last_access = time.monotonic() - 120.0
            fake_mdev._models_dev_refresh_in_flight = True
            self.assertFalse(lowmem.evict_idle_models_dev_cache(60.0))
            fake_mdev._models_dev_refresh_in_flight = False
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "models_dev_cache.json"
                fake_mdev._get_cache_path = lambda: path
                self.assertFalse(lowmem.evict_idle_models_dev_cache(60.0))
                for invalid in ('{"broken":', '{"older":{}}'):
                    path.write_text(invalid, encoding="utf-8")
                    self.assertFalse(lowmem.evict_idle_models_dev_cache(60.0))
                    self.assertIn("openai", fake_mdev._models_dev_cache)
                path.write_text(json.dumps(fake_mdev._models_dev_cache, separators=(",", ":")), encoding="utf-8")
                self.assertTrue(lowmem.evict_idle_models_dev_cache(60.0))
            self.assertEqual(fake_mdev._models_dev_cache, {})
            self.assertEqual(fake_mdev._models_dev_cache_time, 0)
        finally:
            for k, v in saved_mods.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v


class TestModelPicker(unittest.TestCase):
    def setUp(self):
        self.perf = load_module("fnos_picker", PERF_PATH)
        self.hooks = self.perf._LazyPerfFinder.TARGETS

    def test_model_info_read_preserves_profile_and_unknown_implementation(self):
        mod = types.ModuleType("hermes_cli.web_routers.models")
        mod._profile_scope = lambda profile: self.fail("unexpected write lock")
        calls = []
        mod._config_profile_scope = lambda profile: nullcontext(calls.append(profile))
        mod.load_config = lambda: {"model": "saved"}
        exec('''
def _load_config_scoped(profile):
    with _profile_scope(profile):
        return load_config()
''', vars(mod))
        self.hooks[mod.__name__](mod)
        self.assertEqual(mod._load_config_scoped("work"), {"model": "saved"})
        self.assertEqual(calls, ["work"])
        other = mod._load_config_scoped = lambda profile: profile
        self.hooks[mod.__name__](mod)
        self.assertIs(mod._load_config_scoped, other)

    def test_aliases_follow_config_and_registry_for_one_build_only(self):
        answers = iter(range(10))
        metadata = types.SimpleNamespace(_models_dev_id=lambda *a, **kw: next(answers))
        self.hooks["agent.models_dev"](metadata)
        registry = types.SimpleNamespace(bound_registry_key=lambda: ("home", generation))
        cfg = {}

        def build(**kwargs):
            nonlocal generation
            lookup = metadata._models_dev_id
            first = lookup("p", config=cfg), lookup("p", config=cfg)
            generation += 1
            return *first, lookup("p", config=cfg), lookup("p", config={})

        generation = 0
        inventory = types.SimpleNamespace(build_model_options_payload=build)
        self.hooks["hermes_cli.inventory"](inventory)
        with patch.dict(sys.modules, {"providers": registry}):
            self.assertEqual(inventory.build_model_options_payload(), (0, 0, 1, 2))
            self.assertEqual(inventory.build_model_options_payload(), (3, 3, 4, 5))
            self.assertEqual(inventory.build_model_options_payload(refresh=True), (6, 7, 8, 9))

    def test_only_negative_picker_checks_are_shared_in_same_scope(self):
        checks = []
        def check(provider, **kwargs):
            checks.append(provider)
            return provider == "present"

        providers = types.SimpleNamespace(_credential_pool_is_usable=check)
        self.hooks["hermes_cli.model_switch_providers"](providers)
        usable = providers._credential_pool_is_usable
        secrets = types.SimpleNamespace(current_secret_scope=lambda: owner)
        owner = object()
        stamp = ("home", 0, 0, 0)
        self.perf._config_mtime_token = lambda: stamp

        def build():
            nonlocal owner, stamp
            for _ in range(2):
                self.assertFalse(usable("missing", for_picker=True))
                self.assertTrue(usable("present", for_picker=True))
            self.assertEqual(checks, ["missing", "present", "present"])
            owner = object()
            usable("missing", for_picker=True)
            stamp = ("home", 0, 0, 1)
            usable("missing", for_picker=True)
            usable("missing", for_picker=False)
            raise LookupError("inventory unavailable")

        inventory = types.SimpleNamespace(build_model_options_payload=build)
        self.hooks["hermes_cli.inventory"](inventory)
        with patch.dict(sys.modules, {"agent.secret_scope": secrets}):
            with self.assertRaises(LookupError):
                inventory.build_model_options_payload()
            usable("missing", for_picker=True)
            self.assertEqual(checks.count("missing"), 5)

    def test_fast_discovery_requires_saved_models_and_normal_open(self):
        providers = types.SimpleNamespace(
            _credential_pool_is_usable=lambda *a, **kw: False,
            _discover_endpoint_models=lambda *a, **kw: kw["fast_custom_probe"])
        self.hooks["hermes_cli.model_switch_providers"](providers)

        def build(**kwargs):
            return [providers._discover_endpoint_models(None, "url", "custom", saved,
                    probe_live=live, fast_custom_probe=False)
                    for saved, live in [(True, True), (False, True), (True, False)]]

        inventory = types.SimpleNamespace(build_model_options_payload=build)
        self.hooks["hermes_cli.inventory"](inventory)
        self.assertEqual(inventory.build_model_options_payload(), [True, False, False])
        self.assertFalse(any(inventory.build_model_options_payload(refresh=True)))
        self.assertFalse(any(inventory.build_model_options_payload(picker_usage=True)))
        self.assertFalse(any(build()))


class TestCacheRegressions(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.perf = load_module("fnos_perf_regressions", PERF_PATH)
        self.perf._schedule_post_heavy_trim = lambda: None
        self.calls = 0
        self.value = b"old"

        async def backend(scope, receive, send):
            self.calls += 1
            await self.reply(send, self.value if scope["method"] != "HEAD" else b"")

        self.mw = self.perf.FnOSWebPerfMiddleware(backend)

    async def reply(self, send, body):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    async def get(self, path):
        return (await call_asgi(self.mw, "GET", path))[2]

    async def test_config_read_uses_profile_context_without_waiting_for_tool_scan(self):
        active = ContextVar("active")
        lock = asyncio.Lock()

        async def readonly(profile, fn):
            if profile == "missing":
                raise LookupError(profile)
            token = active.set(profile)
            try:
                return await asyncio.to_thread(fn)
            finally:
                active.reset(token)

        async def locked(profile, fn):
            async with lock:
                return await readonly(profile, fn)

        mod = types.ModuleType("config_env")
        mod.scoped_to_thread = locked
        mod.config_scoped_to_thread = readonly
        mod.load_config = lambda: (active.get(), "merged")
        mod.read_raw_config = lambda: (active.get(), "saved")
        mod._normalize_config_for_web = lambda cfg: cfg
        exec('''
async def get_config(profile, include_defaults):
    return await scoped_to_thread(profile, lambda: _normalize_config_for_web(
        load_config() if include_defaults else read_raw_config()))
''', vars(mod))
        patch_scope = self.perf._LazyPerfFinder.TARGETS["hermes_cli.web_routers.config_env"]
        patch_scope(mod)
        patched = mod.scoped_to_thread
        patch_scope(mod)
        self.assertIs(mod.scoped_to_thread, patched)
        async with lock:
            write = asyncio.create_task(mod.scoped_to_thread("c", active.get))
            values = await asyncio.wait_for(asyncio.gather(
                mod.get_config("a", True), mod.get_config("b", False)), 2)
            self.assertEqual(values, [("a", "merged"), ("b", "saved")])
            self.assertFalse(write.done())
            with self.assertRaises(LookupError):
                await mod.get_config("missing", True)
        self.assertEqual(await write, "c")
        self.assertIsNone(active.get(None))

    async def test_only_discovery_callback_uses_read_scope(self):
        profiles = types.ModuleType("hermes_cli.web_server_profiles")
        profiles._config_profile_scope = lambda p: ("read", p)
        tools = types.ModuleType("hermes_cli.web_routers.tools")
        tools._profile_scope = lambda p: ("locked", p)
        tools.load_config = lambda: {}
        exec('''
def get_toolsets(profile):
    _get_effective_configurable_toolsets = _get_platform_tools = None
    _toolset_configuration_platform = _toolset_has_keys = get_nous_subscription_features = None
    def _read():
        return (_profile_scope(profile), load_config(), _get_effective_configurable_toolsets,
                _get_platform_tools, _toolset_configuration_platform, _toolset_has_keys,
                get_nous_subscription_features)[0]
    return _read()

def other_operation(profile):
    return _profile_scope(profile)
''', vars(tools))
        with patch.dict(sys.modules, {profiles.__name__: profiles}):
            hook = self.perf._LazyPerfFinder.TARGETS[tools.__name__]
            hook(tools)
            hook(tools)
            self.assertEqual(tools.get_toolsets('a'), ('read', 'a'))
            self.assertEqual(tools.other_operation('b'), ('locked', 'b'))
            tools.get_toolsets = tools.other_operation
            self.assertEqual(tools.get_toolsets('c'), ('locked', 'c'))

    async def test_unknown_config_handler_keeps_original_lock(self):
        async def locked(profile, fn):
            return fn()

        mod = types.SimpleNamespace(scoped_to_thread=locked, config_scoped_to_thread=locked,
                                    get_config=lambda: None)
        self.perf._patch_config_read_scope(mod)
        self.assertIs(mod.scoped_to_thread, locked)

    async def test_refresh_detaches_old_producer_and_waiters(self):
        path = "/api/model/options"
        entered, release = asyncio.Event(), asyncio.Event()

        async def backend(scope, receive, send):
            snapshot = self.value
            if not entered.is_set():
                entered.set()
                await release.wait()
            if scope["query_string"] == b"refresh=1":
                self.value = snapshot = b"new"
            await self.reply(send, snapshot)

        self.mw.app = backend
        old = asyncio.create_task(self.get(path))
        await asyncio.wait_for(entered.wait(), 2)
        waiter = asyncio.create_task(self.get(path))
        await asyncio.sleep(0)
        try:
            self.assertEqual(await self.get(path + "?refresh=1"), b"new")
            self.assertEqual(await asyncio.wait_for(waiter, 2), b"new")
        finally:
            release.set()
        self.assertEqual(await old, b"old")
        self.assertEqual(await self.get(path), b"new")

    async def test_ws_timings_preserve_frames_and_omit_private_data(self):
        logs, sent = [], []
        self.perf._connection_log = logs.append
        scope = {"type": "websocket", "path": "/api/ws", "query_string": b"private-query"}
        frame = {"type": "websocket.send", "text": "private-content"}
        disconnect = {"type": "websocket.disconnect", "code": 1001, "reason": "private-reason"}

        async def backend(actual, receive, send):
            self.assertIs(actual, scope)
            await send({"type": "websocket.accept"})
            await send(frame)
            self.assertIs(await receive(), disconnect)

        async def receive():
            return disconnect

        async def send(event):
            sent.append(event)

        self.mw.app = backend
        await self.mw(scope, receive, send)
        self.assertIs(sent[1], frame)
        self.assertIn("first_frame_ms=", logs[0])
        self.assertIn("end=disconnect_1001", logs[-1])
        self.assertIn("max_loop_lag_ms=", logs[-1])
        self.assertNotIn("private", str(logs))

        async def broken(event):
            raise BrokenPipeError("private-error")

        with self.assertRaises(BrokenPipeError):
            await self.mw(scope, receive, broken)
        self.assertIn("end=send_error", logs[-1])
        self.assertNotIn("private", str(logs))

    async def test_reconnect_preserves_reads_but_never_reuses_tickets(self):
        path = "/api/webapp/socket-ticket?socket=gateway"
        reads = ("/api/status", "/api/model/options")
        for route in reads:
            self.assertEqual(await self.get(route), b"old")
        for value in (b"first", b"second"):
            self.value = value
            self.assertEqual((await call_asgi(self.mw, "POST", path))[2], value)
            for route in reads:
                self.assertEqual(await self.get(route), b"old")
        self.assertEqual(self.calls, 4)
        await call_asgi(self.mw, "POST", "/auth/logout")
        for route in reads:
            self.assertEqual(await self.get(route), b"second")

    async def test_boot_metadata_keeps_concurrent_status_reads_joined(self):
        started, release = asyncio.Event(), asyncio.Event()
        reads, writes = [], []

        async def backend(scope, receive, send):
            if scope["method"] == "GET":
                reads.append(scope["path"])
                started.set()
                await release.wait()
            else:
                writes.append(scope["path"])
            await self.reply(send, b"ok")

        self.mw.app = backend
        path = "/api/status"
        tasks = [asyncio.create_task(self.get(path))]
        await asyncio.wait_for(started.wait(), 2)
        operations = [("POST", "/api/webapp/socket-ticket"),
                      ("POST", "/api/sessions/owner-backfill"),
                      ("POST", "/api/gateway-connections/last-used"),
                      ("PATCH", "/api/ui-preferences")]
        try:
            for method, route in operations:
                await call_asgi(self.mw, method, route)
                tasks.append(asyncio.create_task(self.get(path)))
                await asyncio.sleep(0)
        finally:
            release.set()
        self.assertEqual(await asyncio.wait_for(asyncio.gather(*tasks), 2), [b"ok"] * len(tasks))
        self.assertEqual(await self.get(path), b"ok")
        self.assertEqual(reads, [path])
        self.assertEqual(writes, [route for _, route in operations])

    async def test_ui_write_invalidates_only_preferences_and_unknown_writes_clear_all(self):
        ui, config = "/api/ui-preferences", "/api/config"
        for path in (ui, config):
            self.assertEqual(await self.get(path), b"old")
        self.value = b"new"
        await call_asgi(self.mw, "PATCH", ui)
        self.assertEqual(await self.get(ui), b"new")
        self.assertEqual(await self.get(config), b"old")
        for method, route in (("PUT", ui), ("POST", "/api/gateway-connections/other"),
                              ("POST", "/api/profiles/active"), ("POST", "/auth/password-login")):
            self.value = route.encode()
            await call_asgi(self.mw, method, route)
            for path in (ui, config):
                self.assertEqual(await self.get(path), self.value)

    async def test_slow_boot_logs_are_bounded_and_omit_queries(self):
        logs = []
        self.perf._connection_log = logs.append
        now = 0.0
        self.perf.time = types.SimpleNamespace(monotonic=lambda: now)

        async def backend(scope, receive, send):
            nonlocal now
            now += 0.75
            await self.reply(send, b"private")

        self.mw.app = backend
        for n in range(2):
            await self.get(f"/api/status?private={n}")
        await self.get("/api/sessions/private")
        await self.get("/api/tools/toolsets?private=1")
        await self.get("/api/tools/toolsets/private/config")
        await call_asgi(self.mw, "POST", "/api/webapp/socket-ticket?private=1")
        now += 30
        await self.get("/api/status?private=2")
        self.assertEqual(logs, ["slow_read_ms=750 path=/api/status",
                                "slow_read_ms=750 path=/api/tools/toolsets",
                                "slow_ticket_ms=750", "slow_read_ms=750 path=/api/status"])

    async def test_write_clears_reads_started_before_commit(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def backend(scope, receive, send):
            if scope["method"] == "POST":
                entered.set()
                await release.wait()
                self.value = b"updated"
            await self.reply(send, self.value)

        self.mw.app = backend
        write = asyncio.create_task(call_asgi(self.mw, "POST", "/api/config"))
        await asyncio.wait_for(entered.wait(), 2)
        self.assertEqual(await self.get("/api/config"), b"old")
        release.set()
        await write
        self.assertEqual(await self.get("/api/config"), b"updated")

    async def test_live_routes_and_independent_ttl_switches(self):
        for path in ("/api/local-models/status", "/api/webapp-access/status",
                     "/api/messaging/platforms", "/api/tools/computer-use/status"):
            self.value = b"loading"
            self.assertEqual(await self.get(path), b"loading")
            self.value = b"done"
            self.assertEqual(await self.get(path), b"done")
        self.perf._BOOT_API_CACHE_TTL_S = 0
        for path in ("/api/skills", "/api/models", "/api/analytics/models", "/api/dashboard/themes"):
            self.assertEqual(self.perf._route_cache_ttl(path), 0)
        self.assertGreater(self.perf._route_cache_ttl("/api/model/options"), 0)
        self.perf._BOOT_API_CACHE_TTL_S = 15
        self.perf._MODEL_API_CACHE_TTL_S = 0
        for path in ("/api/model/options", "/api/model/auxiliary", "/api/config/defaults"):
            self.assertEqual(self.perf._route_cache_ttl(path), 0)
        self.assertGreater(self.perf._route_cache_ttl("/api/skills"), 0)

    async def test_named_profile_and_current_home(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            work = base / "secondary"
            work.mkdir()
            profiles = types.SimpleNamespace(_resolve_profile_dir=lambda name: {"work": work}[name])
            current = types.SimpleNamespace(get_hermes_home=lambda: base)
            with patch.dict(sys.modules, {"hermes_cli.web_server_profiles": profiles, "hermes_constants": current}):
                path = "/api/config?profile=work"
                self.assertEqual(await self.get(path), b"old")
                self.value = b"new"
                self.assertEqual(await self.get(path), b"old")
                (work / "config.yaml").touch()
                self.assertEqual(await self.get(path), b"new")
                self.assertEqual(await self.get("/api/config"), b"new")
                current.get_hermes_home = lambda: work
                self.value = b"changed"
                self.assertEqual(await self.get("/api/config"), b"changed")
                await self.get("/api/config?profile=missing")
                self.value = b"uncached"
                self.assertEqual(await self.get("/api/config?profile=missing"), b"uncached")

    async def test_timeout_short_http_ttl_probe_retry_and_manual_refresh(self):
        results = iter([0, 128000, 240000, 360000])
        models = types.SimpleNamespace(_bounded_context_length_probe=lambda *args: next(results))
        with patch.dict(sys.modules, {"hermes_cli.web_routers.models": models}):
            self.perf._patch_model_info_probe()
        clock = types.SimpleNamespace(monotonic=lambda: 100.0)
        self.perf.time = clock
        path = "/api/model/info"

        async def backend(scope, receive, send):
            if scope["path"] == "/api/model/options":
                await self.reply(send, b"{}")
                return
            length = models._bounded_context_length_probe("m", {}, "url", "provider")
            await self.reply(send, json.dumps({"auto_context_length": length}).encode())

        self.mw.app = backend
        self.assertEqual(json.loads(await self.get(path))["auto_context_length"], 0)
        clock.monotonic = lambda: 106.0
        self.assertEqual(json.loads(await self.get(path))["auto_context_length"], 128000)
        clock.monotonic = lambda: 200.0
        self.assertEqual(json.loads(await self.get(path))["auto_context_length"], 128000)
        self.assertEqual(json.loads(await self.get(path + "?refresh=1"))["auto_context_length"], 240000)
        self.assertEqual(json.loads(await self.get(path))["auto_context_length"], 240000)
        await self.get("/api/model/options?refresh=1")
        self.assertEqual(json.loads(await self.get(path))["auto_context_length"], 360000)

    def patch_resolver(self, resolver, budget="0.02"):
        models = types.SimpleNamespace(
            _bounded_context_length_probe=lambda *args: self.fail("unexpected nested resolver"),
            _context_length_with_endpoint_key=resolver,
            _MODEL_INFO_PROBE_BUDGET_S=5.0,
        )
        with patch.dict(sys.modules, {"hermes_cli.web_routers.models": models}):
            with patch.dict(os.environ, HERMES_FNOS_MODEL_PROBE_BUDGET_S=budget):
                self.perf._patch_model_info_probe()
        return models._bounded_context_length_probe

    async def test_slow_probe_single_flight_late_result_and_profile_context(self):
        home = ContextVar("home", default="wrong")
        home.set("active")
        entered, release = threading.Event(), threading.Event()
        calls = []

        def resolve(*args):
            calls.append(home.get())
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            return 128000

        probe = self.patch_resolver(resolve, budget="")
        self.perf.time = types.SimpleNamespace(monotonic=lambda: 100.0)

        async def backend(scope, receive, send):
            length = await asyncio.to_thread(probe, "m", {}, "url", "provider")
            await self.reply(send, json.dumps({"auto_context_length": length}).encode())

        self.mw.app = backend
        path = "/api/model/info"
        try:
            first = await asyncio.wait_for(self.get(path), 1)
            self.assertEqual(json.loads(first)["auto_context_length"], 0)
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            self.assertEqual(await self.get(path + "?n=2"), first)
            self.assertEqual(calls, ["active"])
        finally:
            release.set()
        self.perf.time.monotonic = lambda: 101.1
        self.assertEqual(json.loads(await self.get(path))["auto_context_length"], 128000)
        self.assertEqual(calls, ["active"])

    async def test_probe_worker_limit_and_refresh_during_lookup(self):
        calls, workers = [], []
        release = threading.Event()

        def resolve(model, *args):
            calls.append(model)
            workers.append(threading.current_thread())
            if len(calls) <= 2:
                release.wait(3)
                return 32000
            return 64000

        probe = self.patch_resolver(resolve, budget="0.1")
        try:
            for model in ("a", "b", "c"):
                self.assertEqual(await asyncio.to_thread(probe, model, {}, "url", "p"), 0)
            self.assertCountEqual(calls, ["a", "b"])
            await self.get("/api/model/options?refresh=true")
        finally:
            release.set()
            for worker in workers:
                await asyncio.to_thread(worker.join, 1)
        self.assertEqual(probe("a", {}, "url", "p"), 64000)
        self.assertEqual(len(calls), 3)

    async def test_probe_failure_backoff_then_fast_success(self):
        results = iter([0, 96000])

        def resolve(*args):
            value = next(results)
            if not value:
                raise OSError("offline")
            return value

        self.perf.time = types.SimpleNamespace(monotonic=lambda: 100.0)
        probe = self.patch_resolver(resolve, budget="0.5")
        args = ("m", {}, "url", "p")
        self.assertEqual(probe(*args), 0)
        self.perf.time.monotonic = lambda: 103.0
        self.assertEqual(probe(*args), 0)
        self.perf.time.monotonic = lambda: 106.0
        self.assertEqual(probe(*args), 96000)
        self.assertEqual(probe(*args), 96000)

    async def test_probe_tracks_named_profile_files(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            values = iter([64000, 128000])
            models = types.SimpleNamespace(_bounded_context_length_probe=lambda *args: next(values))
            profiles = types.SimpleNamespace(_resolve_profile_dir=lambda name: home)
            with patch.dict(sys.modules, {"hermes_cli.web_routers.models": models,
                                          "hermes_cli.web_server_profiles": profiles}):
                self.perf._patch_model_info_probe()
                probe = models._bounded_context_length_probe
                args = ("m", {}, "url", "provider", "work")
                self.assertEqual(probe(*args), 64000)
                self.assertEqual(probe(*args), 64000)
                (home / "auth.json").touch()
                self.assertEqual(probe(*args), 128000)

    async def test_byte_cap_lru_and_idle_expiry(self):
        self.perf._READ_CACHE_MAX_BYTES = 6
        self.perf._READ_CACHE_SWEEP_S = 0.01
        self.perf.time = types.SimpleNamespace(monotonic=lambda: 100.0)
        for k in (1, 2, 1, 3):
            await self.get(f"/api/config?id={k}")
        self.assertEqual(self.calls, 3)
        self.assertEqual([key[1] for key in self.mw._read_cache], [b"id=1", b"id=3"])
        self.perf.time.monotonic = lambda: 200.0
        await asyncio.sleep(0.04)
        self.assertFalse(self.mw._read_cache)
        self.assertIsNone(self.mw._sweep_handle)

    async def test_idle_static_cache_expires_without_api_reads(self):
        self.perf._READ_CACHE_SWEEP_S = 0.01
        self.perf.time = types.SimpleNamespace(monotonic=lambda: 100.0)
        cache = self.mw._asset_cache
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "assets").mkdir()
            path = root / "assets/main.js"
            path.write_bytes(b"test")
            gz = path.with_name("main.js.gz")
            gz.write_bytes(gzip.compress(b"test"))
            self.mw._web_dist = lambda: root
            await call_asgi(self.mw, "GET", "/assets/main.js", [(b"accept-encoding", b"gzip")])
            self.perf.time.monotonic = lambda: 340.0
            self.assertEqual(cache.get(gz.resolve(), gz.stat().st_mtime_ns, gz.stat().st_size), gz.read_bytes())
            self.perf.time.monotonic = lambda: 401.0
            await asyncio.sleep(0.05)
            self.assertTrue(cache)
            self.perf.time.monotonic = lambda: 641.0
            await asyncio.sleep(0.05)
            self.assertFalse(cache)
            self.assertEqual(cache._total_bytes, 0)
            self.assertIsNone(self.mw._sweep_handle)

    async def test_head_never_seeds_empty_get_and_matches_encoding(self):
        for size in (7, 2000):
            path = f"/api/config?n={size}"
            self.value = b"x" * size
            await call_asgi(self.mw, "HEAD", path)
            self.assertEqual(await self.get(path), self.value)
            for headers in ([], [(b"accept-encoding", b"gzip")]):
                _, get_headers, body = await call_asgi(self.mw, "GET", path, headers)
                _, head_headers, empty = await call_asgi(self.mw, "HEAD", path, headers)
                self.assertEqual(empty, b"")
                self.assertEqual(head_headers, get_headers)
                self.assertEqual(int(head_headers[b"content-length"]), len(body))

    async def test_docs_removed_without_removing_custom_routes(self):
        routes = [types.SimpleNamespace(name=name, path=path) for name, path in (
            ("openapi", "/schema"), ("swagger_ui_html", "/docs"), ("redoc_html", "/redoc"),
            ("swagger_ui_redirect", "/redirect"), ("custom", "/docs"), ("openapi", "/custom"),
        )]
        app = types.SimpleNamespace(routes=routes, openapi_url="/schema", docs_url="/docs",
                                    redoc_url="/redoc", swagger_ui_oauth2_redirect_url="/redirect")
        with patch.dict(os.environ, HERMES_FNOS_KEEP_OPENAPI="1"):
            self.perf._trim_fastapi_openapi(app)
        self.assertEqual(len(routes), 6)
        self.perf._trim_fastapi_openapi(app)
        self.assertEqual([r.path for r in routes], ["/docs", "/custom"])

    async def test_only_one_cold_registry_load(self):
        import threading
        lowmem = load_module("fnos_lowmem_regressions", LOWMEM_PATH)
        registry = types.SimpleNamespace(_models_dev_cache={})
        loads = []
        started, release = threading.Event(), threading.Event()

        def fetch(force_refresh=False, *, allow_network=True):
            if not registry._models_dev_cache:
                loads.append(allow_network)
                started.set()
                if not release.wait(3):
                    raise TimeoutError("cold load not released")
                registry._models_dev_cache = {"models": {}}
            return registry._models_dev_cache

        registry.fetch_models_dev = fetch
        with patch.dict(sys.modules, {"agent.models_dev": registry}):
            lowmem._ensure_models_dev_access_hook()
            tasks = [asyncio.create_task(asyncio.to_thread(registry.fetch_models_dev, allow_network=flag))
                     for flag in (True, False, True)]
            self.assertTrue(await asyncio.to_thread(started.wait, 2))
            release.set()
            values = await asyncio.gather(*tasks)
            self.assertEqual(loads, [False])
            self.assertTrue(all(value is values[0] for value in values))


def os_urandom_like(n: int) -> bytes:
    """Deterministic incompressible pseudo-random bytes for testing precompression skip logic."""
    out = bytearray()
    state = 0x12345678
    while len(out) < n:
        state = (1103515245 * state + 12345) & 0x7FFFFFFF
        out.append((state >> 16) & 0xFF)
    return bytes(out)


if __name__ == "__main__":
    unittest.main()
