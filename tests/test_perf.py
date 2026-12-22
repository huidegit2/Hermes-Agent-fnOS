#!/usr/bin/env python3
"""Unit tests for app/server/portal_perf.py and supervisor precompression."""

from __future__ import annotations

import asyncio
import gzip
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest

ROOT = Path(__file__).resolve().parent.parent
PERF_PATH = ROOT / "app" / "server" / "portal_perf.py"
SUPERVISOR_PATH = ROOT / "app" / "server" / "supervisor.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


async def call_asgi(app, method: str, path: str, headers: list[tuple[bytes, bytes]] | None = None):
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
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
                '<!doctype html><html><head><script type="module" src="./assets/entry-111.js"></script></head><body></body></html>',
                encoding="utf-8",
            )

            self.assertTrue(sup.patch_webapp_notranslate(dist))
            html = index_html.read_text(encoding="utf-8")
            self.assertIn('href="./assets/main-aaa.js"', html)
            self.assertIn('href="./assets/browser-transport-bbb.js"', html)
            self.assertIn('href="./assets/vendor-react-ccc.js"', html)
            self.assertIn('href="./assets/sdk-ddd.js"', html)
            # Non-core lazy route chunk should not be preloaded
            self.assertNotIn("settings-general-eee.js", html)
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
            gz_js = assets / "main-123.js.gz"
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
