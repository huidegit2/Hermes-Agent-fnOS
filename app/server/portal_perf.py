"""ASGI request routing, read caching and lazy Gateway performance hooks for fnOS.

The venv .pth entry calls install_gateway_perf(). Only the gateway process
installs the import finder. Upstream Hermes modules load on first use.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import Context
import hashlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import parse_qsl


def _source_helper(name: str):
    """Load a sibling of this standalone source file without changing sys.path."""
    path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load performance helper {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if Path(__file__).stem == "_hermes_fnos_perf":
    import _hermes_fnos_perf_hooks as _hooks
    import _hermes_fnos_perf_http as _http
    import _hermes_fnos_perf_models as _models
else:
    # Each direct source load gets its own probe generation and trim scheduler.
    _hooks = _source_helper("portal_perf_hooks")
    _http = _source_helper("portal_perf_http")
    _models = _source_helper("portal_perf_models")

_HotAssetCache = _http.HotAssetCache
_schedule_post_heavy_trim = _hooks.schedule_post_heavy_trim
_patch_status_helpers = _hooks.patch_status_helpers
_patch_uvicorn_builder = _hooks.patch_uvicorn_builder
_patch_config_read_scope = _hooks.patch_config_read_scope
_trim_fastapi_openapi = _hooks.trim_fastapi_openapi
_native_asset = None

_STATUS_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_STATUS_CACHE_TTL", "4.0") or "4.0")
_BOOT_API_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_BOOT_CACHE_TTL", "15.0") or "15.0")
_MODEL_API_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_MODEL_CACHE_TTL", "60.0") or "60.0")
_READ_CACHE_MAX_ENTRIES = 96
_READ_CACHE_MAX_BYTES = 12 * 1024 * 1024
_READ_CACHE_SWEEP_S = 60.0
_READ_CACHE_MAX_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB per cached response

_STATIC_MEM_CACHE_MAX_BYTES = max(
    0, int(float(os.environ.get("HERMES_FNOS_STATIC_MEM_MB", "6") or "6") * 1024 * 1024)
)
_STATIC_MEM_SINGLE_MAX_BYTES = 3 * 1024 * 1024  # 3 MiB per static .gz asset

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Webapp issues these during boot. They touch the connection registry's last-used
# field, legacy session ownership, or the UI preferences document respectively.
# No session rows or registry responses are cached here. Keep all other writes,
# including login, logout and profile/config changes, on full invalidation.
_SCOPED_WRITES = frozenset({
    ("POST", "/api/gateway-connections/last-used"),
    ("POST", "/api/sessions/owner-backfill"),
    ("PATCH", "/api/ui-preferences"),
})

_BOOT_TIMING_PATHS = frozenset({
    "/api/ui-preferences", "/api/status", "/api/profiles", "/api/profiles/active",
    "/api/config", "/api/profiles/sessions/sidebar", "/api/fs/default-cwd",
    "/api/tools/toolsets", "/api/skills", "/api/model/options", "/api/model/info",
})

# Heavy catalog routes whose JSON parsing leaves temporary arena fragmentation on ARM64;
# schedule a debounced background gc.collect() + malloc_trim(0) shortly after serving them.
_HEAVY_TRIM_ROUTES: frozenset[str] = frozenset({
    "/api/model/options",
    "/api/providers/oauth",
    "/api/dashboard/plugins/catalog",
    "/api/config/schema",
})

_MODEL_REFRESH_PATHS = frozenset({"/api/model/info", "/api/model/options"})

_TRUTHY_QUERY_VALUES = frozenset({"1", "true", "yes", "on"})


def _monotonic() -> float:
    """Keep the HTTP, asset and probe caches on the same clock."""
    return time.monotonic()


def _is_refresh_query(query_string: bytes) -> bool:
    if not query_string:
        return False
    try:
        for k, v in parse_qsl(query_string.decode("latin-1", errors="ignore"), keep_blank_values=True):
            if k.lower() == "refresh" and v.strip().lower() in _TRUTHY_QUERY_VALUES:
                return True
    except Exception:
        return False
    return False


def _route_cache_ttl(path: str) -> float:
    if path == "/api/status":
        return _STATUS_CACHE_TTL_S
    # Runtime status (local progress, web access, messaging, computer use) must stay live.
    if path == "/api/config/defaults":
        return max(_MODEL_API_CACHE_TTL_S, 300.0) if _MODEL_API_CACHE_TTL_S > 0 else 0.0
    if path in (
        "/api/model/options", "/api/model/info", "/api/providers/oauth",
        "/api/local-models/hardware", "/api/tools/terminal/backends",
        "/api/tools/toolsets", "/api/config/schema", "/api/cron/blueprints",
    ):
        return max(_MODEL_API_CACHE_TTL_S, 0.0)
    if path in ("/api/model/auxiliary", "/api/model/moa", "/api/providers/custom-endpoints", "/api/delegation/routing"):
        return max(0.0, min(_MODEL_API_CACHE_TTL_S, 30.0))
    if _BOOT_API_CACHE_TTL_S <= 0:
        return 0.0
    if path in (
        "/api/mcp/servers", "/api/audio/voice-config", "/api/skills",
        "/api/dashboard/plugins", "/api/dashboard/plugins/catalog", "/api/dashboard/themes",
        "/api/models", "/api/analytics/models",
    ):
        return max(_BOOT_API_CACHE_TTL_S, 30.0)
    if path in (
        "/api/ui-preferences", "/api/config", "/api/config/issues", "/api/env",
        "/api/profiles", "/api/profiles/active",
    ):
        return _BOOT_API_CACHE_TTL_S
    return 0.0


_ConfigStamp = tuple[str, int, int, int]


def _config_mtime_token(profile: str | None = None) -> _ConfigStamp | None:
    """Use the gateway's own profile resolver. Never guess a named profile's directory."""
    name = (profile or "").strip()
    try:
        if name and name.lower() != "current":
            from hermes_cli.web_server_profiles import _resolve_profile_dir
            base = _resolve_profile_dir(name)
        else:
            current_home = getattr(sys.modules.get("hermes_constants"), "get_hermes_home", None)
            home = current_home() if current_home else os.environ.get("HERMES_HOME", "")
            if not home:
                return ("", 0, 0, 0)
            base = Path(home)
    except Exception:
        # Unknown profile or changed upstream API: leave validation to the route.
        return None
    stamps: list[int] = []
    for fname in ("config.yaml", ".env", "auth.json"):
        try:
            stamps.append(os.stat(base / fname).st_mtime_ns)
        except FileNotFoundError:
            stamps.append(0)
        except OSError:
            return None
    return (str(base), stamps[0], stamps[1], stamps[2])


def _model_info_resolved(body: bytes) -> bool:
    # A timed-out probe also needs to bypass the outer HTTP cache.
    try:
        return json.loads(body).get("auto_context_length", 0) > 0
    except (AttributeError, TypeError, ValueError):
        return False


def _connection_log(metrics: str) -> None:
    try:
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} fnOS connection: {metrics}",
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed log stream must not break the connection.


async def _observe_gateway_socket(app, scope, receive, send) -> None:
    """Measure ASGI boundaries without inspecting payloads, headers or URLs."""
    loop = asyncio.get_running_loop()
    start = loop.time()
    label = f"ws={time.monotonic_ns():x}"
    accepted = first = -1
    max_lag = max_send = 0.0
    end = "app_return"

    def sample(expected):
        nonlocal timer, max_lag
        now = loop.time()
        max_lag = max(max_lag, now - expected)
        timer = loop.call_at(now + 1, sample, now + 1, context=Context())

    async def read():
        nonlocal end
        event = await receive()
        if event["type"] == "websocket.disconnect":
            code = event.get("code")
            end = f"disconnect_{code}" if type(code) is int else "disconnect"
        return event

    async def write(event):
        nonlocal accepted, first, max_send, end
        before = loop.time()
        try:
            await send(event)
        except OSError:
            end = "send_error"
            raise
        now = loop.time()
        max_send = max(max_send, now - before)
        if event["type"] == "websocket.accept":
            accepted = round((now - start) * 1000)
        elif event["type"] == "websocket.send" and first < 0:
            first = round((now - start) * 1000)
            _connection_log(f"{label} accept_ms={accepted} first_frame_ms={first}")
        elif event["type"] == "websocket.close" and end == "app_return":
            end = "app_close"

    timer = loop.call_at(start + 1, sample, start + 1, context=Context())
    try:
        await app(scope, read, write)
    finally:
        timer.cancel()
        now = loop.time()
        max_lag = max(max_lag, now - timer.when())
        _connection_log(f"{label} end={end} duration_ms={round((now-start)*1000)} "
                        f"accept_ms={accepted} first_frame_ms={first} "
                        f"max_send_ms={round(max_send*1000)} max_loop_lag_ms={round(max_lag*1000)}")


class FnOSWebPerfMiddleware:
    """ASGI middleware: zero-CPU precompressed static serving with hot LRU memory cache,
    static Cache-Control, dynamic GZip, and auth-scoped single-flight TTL caching storing
    only compact pre-gzipped payloads for /api/status, Model Settings, and Settings APIs."""

    def __init__(self, app, fastapi_app=None) -> None:
        self.app = app
        self.fastapi_app = fastapi_app
        # key -> (expires_at, config_stamp, headers_without_encoding, payload_bytes, is_gzipped)
        # Storing only gzipped bytes when compressible cuts cache RAM by ~80% on 4 GB NAS.
        self._read_cache: OrderedDict[
            tuple[str, bytes, str],
            tuple[float, _ConfigStamp, list[tuple[bytes, bytes]], bytes, bool],
        ] = OrderedDict()
        self._sweep_handle: asyncio.TimerHandle | None = None
        self._inflight: dict[tuple[str, bytes, str], asyncio.Event] = {}
        self._slow_read_logged_at: dict[str, float] = {}
        self._asset_cache = _HotAssetCache(
            _STATIC_MEM_CACHE_MAX_BYTES, _STATIC_MEM_SINGLE_MAX_BYTES, clock=_monotonic,
        )

    def _read_cache_key(self, scope, req_headers: list[tuple[bytes, bytes]]) -> tuple[str, bytes, str]:
        # Scope strictly by auth credentials + Host so signed-out and signed-in / loopback vs LAN
        # callers can never share cached projections.
        h = hashlib.sha256()
        for hdr_name in (b"cookie", b"authorization", b"x-hermes-session-token", b"host", b"x-forwarded-host"):
            h.update(hdr_name)
            h.update(b":")
            h.update(_http.get_header(req_headers, hdr_name))
            h.update(b"\n")
        return (scope.get("path", ""), bytes(scope.get("query_string") or b""), h.hexdigest())

    def _invalidate_read_cache(self, path: str | None = None) -> None:
        paths = _MODEL_REFRESH_PATHS if path in _MODEL_REFRESH_PATHS else {path}
        for key in list(self._read_cache):
            if path is None or key[0] in paths:
                del self._read_cache[key]
        # The event's identity is the generation token: wake waiters and detach
        # old producers so they cannot repopulate a freshly invalidated entry.
        for key in list(self._inflight):
            if path is None or key[0] in paths:
                self._inflight.pop(key).set()

    def _prune_expired(self) -> None:
        now = _monotonic()
        for key in [k for k, v in self._read_cache.items() if v[0] <= now]:
            del self._read_cache[key]

    def _schedule_sweep(self) -> None:
        if (self._read_cache or self._asset_cache) and self._sweep_handle is None:
            self._sweep_handle = asyncio.get_running_loop().call_later(
                _READ_CACHE_SWEEP_S, self._sweep, context=Context()
            )

    def _sweep(self) -> None:
        self._sweep_handle = None
        self._prune_expired()
        self._asset_cache.prune_idle()
        self._schedule_sweep()

    def _store_read(self, key, ttl_s, stamp, headers, payload, is_gz) -> None:
        if len(payload) > _READ_CACHE_MAX_BYTES:
            return
        self._prune_expired()
        self._read_cache.pop(key, None)
        # At most 96 entries; recompute on insertion rather than duplicate accounting
        # in every invalidation, expiry, and replacement path.
        total = len(payload) + sum(len(entry[3]) for entry in self._read_cache.values())
        while len(self._read_cache) >= _READ_CACHE_MAX_ENTRIES or total > _READ_CACHE_MAX_BYTES:
            _, evicted = self._read_cache.popitem(last=False)
            total -= len(evicted[3])
        self._read_cache[key] = (_monotonic() + ttl_s, stamp, headers, payload, is_gz)
        self._schedule_sweep()

    def _lookup_read_cache(self, key, stamp: _ConfigStamp):
        entry = self._read_cache.get(key)
        if entry is None:
            return None
        expires_at, cfg_stamp, headers, payload, is_gz = entry
        if expires_at <= _monotonic() or cfg_stamp != stamp:
            del self._read_cache[key]
            return None
        self._read_cache.move_to_end(key)
        return headers, payload, is_gz

    async def _handle_cached_read(
        self,
        scope,
        receive,
        send,
        req_headers: list[tuple[bytes, bytes]],
        *,
        path: str,
        method: str,
        wants_gzip: bool,
        ttl_s: float,
    ) -> None:
        key = self._read_cache_key(scope, req_headers)
        profile = dict(parse_qsl(key[1].decode("utf-8", errors="replace"), keep_blank_values=True)).get("profile")
        deadline = _monotonic() + 20.0
        while True:
            cfg_stamp = _config_mtime_token(profile)
            if cfg_stamp is None:
                await self.app(scope, receive, send)
                return
            hit = self._lookup_read_cache(key, cfg_stamp)
            if hit is not None:
                await _http.send_cached_response(send, *hit, method=method, wants_gzip=wants_gzip)
                return
            # A cold HEAD may have no body; it must never seed an empty GET entry.
            if method == "HEAD":
                await self.app(scope, receive, send)
                return
            inflight = self._inflight.get(key)
            if inflight is None:
                break
            try:
                await asyncio.wait_for(inflight.wait(), timeout=deadline - _monotonic())
            except asyncio.TimeoutError:
                # Do not replace a newer producer or cache this fallback response.
                await self.app(scope, receive, send)
                return

        done = asyncio.Event()
        self._inflight[key] = done
        captured_status = 0
        captured_headers: list[tuple[bytes, bytes]] = []
        captured_chunks: list[bytes] = []

        async def capture_send(message: dict) -> None:
            nonlocal captured_status, captured_headers
            mtype = message.get("type")
            if mtype == "http.response.start":
                captured_status = int(message.get("status", 200))
                captured_headers = list(message.get("headers") or [])
            elif mtype == "http.response.body":
                chunk = message.get("body", b"") or b""
                if chunk:
                    captured_chunks.append(chunk)

        try:
            await self.app(scope, receive, capture_send)
            raw_body = b"".join(captured_chunks)
            cacheable = (
                captured_status == 200
                and len(raw_body) <= _READ_CACHE_MAX_BODY_BYTES
                and not _http.has_header(captured_headers, b"content-encoding")
                and not _http.has_header(captured_headers, b"set-cookie")
            )
            if cacheable:
                stored_payload, should_store_gz = _http.encode_cached_body(captured_headers, raw_body)
                if self._inflight.get(key) is done:
                    if path == "/api/model/info" and not _model_info_resolved(raw_body):
                        # Briefly coalesce parallel reads, then expose late probe results.
                        ttl_s = min(ttl_s, 1.0)
                    self._store_read(key, ttl_s, cfg_stamp, captured_headers, stored_payload, should_store_gz)
                await _http.send_cached_response(
                    send, captured_headers, stored_payload, should_store_gz, method=method, wants_gzip=wants_gzip
                )
            else:
                await send({"type": "http.response.start", "status": captured_status or 500, "headers": captured_headers})
                await send({"type": "http.response.body", "body": raw_body, "more_body": False})
            if path in _HEAVY_TRIM_ROUTES:
                _schedule_post_heavy_trim()
        finally:
            if self._inflight.get(key) is done:
                self._inflight.pop(key, None)
            done.set()

    def _web_dist(self) -> Path | None:
        if self.fastapi_app is not None:
            dist = getattr(self.fastapi_app.state, "web_dist", None)
            if dist:
                return Path(dist)
        env_dist = os.environ.get("HERMES_WEBAPP_DIST", "").strip()
        if env_dist:
            return Path(env_dist)
        return None

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "websocket" and scope.get("path") == "/api/ws":
            await _observe_gateway_socket(self.app, scope, receive, send)
            return
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        # Each reconnect mints a fresh one-use ticket. It changes neither the
        # login nor the cached projections; don't discard other in-flight reads.
        if method == "POST" and path == "/api/webapp/socket-ticket":
            started = time.monotonic()
            try:
                await self.app(scope, receive, send)
            finally:
                elapsed = time.monotonic() - started
                if elapsed >= 0.5:
                    _connection_log(f"slow_ticket_ms={round(elapsed * 1000)}")
            return
        mutation = method in _MUTATING_METHODS and path.startswith(("/api/", "/auth/"))
        refresh = method in ("GET", "HEAD") and _is_refresh_query(scope.get("query_string") or b"")
        if mutation or refresh:
            target = path if refresh or (method, path) in _SCOPED_WRITES else None
            # Ordinary writes invalidate HTTP projections. Probe keys also track
            # profile file changes, so unrelated POSTs need not trigger network I/O.
            if refresh and path in _MODEL_REFRESH_PATHS:
                _models.invalidate_probes()
            self._invalidate_read_cache(target)
            try:
                await self._serve_http(scope, receive, send, method, path, bypass=True)
            finally:
                # A read started during a slow write can still have seen pre-commit data.
                if refresh and path == "/api/model/options":
                    _models.invalidate_probes()
                self._invalidate_read_cache(target)
            return
        if method == "GET" and path in _BOOT_TIMING_PATHS:
            started = time.monotonic()
            try:
                await self._serve_http(scope, receive, send, method, path)
            finally:
                now = time.monotonic()
                elapsed = now - started
                # Fixed paths only, no query strings. Bound log volume on a busy NAS.
                last = self._slow_read_logged_at.get(path)
                if elapsed >= 0.5 and (last is None or now - last >= 30):
                    self._slow_read_logged_at[path] = now
                    _connection_log(f"slow_read_ms={round(elapsed * 1000)} path={path}")
            return
        await self._serve_http(scope, receive, send, method, path)

    async def _serve_http(self, scope, receive, send, method, path, *, bypass=False) -> None:
        req_headers = list(scope.get("headers") or [])
        wants_gzip = _http.accepts_gzip(req_headers)
        if not bypass and method in ("GET", "HEAD"):
            ttl_s = _route_cache_ttl(path)
            if ttl_s > 0:
                await self._handle_cached_read(
                    scope, receive, send, req_headers, path=path, method=method,
                    wants_gzip=wants_gzip, ttl_s=ttl_s,
                )
                return

        # Fast-path: zero-CPU precompressed static assets (.gz) + hot LRU memory cache.
        # Skip CSS when X-Forwarded-Prefix rewrite applies.
        if (
            wants_gzip
            and method in ("GET", "HEAD")
            and not _http.has_header(req_headers, b"range")
            and not (path.endswith(".css") and bool(_http.get_header(req_headers, b"x-forwarded-prefix").strip()))
        ):
            web_dist = self._web_dist()
            if web_dist is not None:
                match = _http.resolve_precompressed_asset(web_dist, path, _native_asset)
                if match is not None:
                    await _http.serve_precompressed(
                        scope, send, match, req_headers, cache=self._asset_cache,
                        single_max_bytes=_STATIC_MEM_SINGLE_MAX_BYTES, schedule_sweep=self._schedule_sweep,
                    )
                    return

        send_wrapper = _http.wrap_send(send, method=method, path=path, wants_gzip=wants_gzip)
        await self.app(scope, receive, send_wrapper)
        if path in _HEAVY_TRIM_ROUTES:
            _schedule_post_heavy_trim()


def _patch_model_info_probe() -> None:
    _models.patch_model_info_probe(
        cache_ttl=_MODEL_API_CACHE_TTL_S, config_stamp=_config_mtime_token, clock=_monotonic,
    )


def _patch_picker_inventory(module) -> None:
    _models.patch_picker_inventory(module, log=_connection_log)


def _patch_picker_providers(module) -> None:
    _models.patch_picker_providers(module, config_stamp=lambda: _config_mtime_token())


def attach_perf_middleware(fastapi_app) -> bool:
    """Idempotently attach FnOSWebPerfMiddleware to a FastAPI app."""
    if getattr(fastapi_app.state, "_fnos_web_perf_attached", False):
        return False
    fastapi_app.add_middleware(FnOSWebPerfMiddleware, fastapi_app=fastapi_app)
    fastapi_app.state._fnos_web_perf_attached = True
    _trim_fastapi_openapi(fastapi_app)
    _patch_status_helpers()
    _patch_model_info_probe()
    _hooks.prewarm_modules_background()
    return True


class _LazyHookLoader(importlib.abc.Loader):
    def __init__(self, wrapped_loader, callback) -> None:
        self._wrapped = wrapped_loader
        self._callback = callback

    def create_module(self, spec):
        if hasattr(self._wrapped, "create_module"):
            return self._wrapped.create_module(spec)
        return None

    def exec_module(self, module) -> None:
        self._wrapped.exec_module(module)
        try:
            self._callback(module)
        except Exception:
            pass


def _on_web_server_loaded(module) -> None:
    _patch_uvicorn_builder(module, "_build_uvicorn_server")
    app = getattr(module, "app", None)
    if app is not None:
        attach_perf_middleware(app)


def _on_lifecycle_loaded(module) -> None:
    _patch_uvicorn_builder(module, "build_listener_server")


class _LazyPerfFinder(importlib.abc.MetaPathFinder):
    TARGETS = {
        "hermes_cli.web_routers.models": _models.patch_model_info_read,
        "hermes_cli.inventory": _patch_picker_inventory,
        "hermes_cli.model_switch_providers": _patch_picker_providers,
        "agent.models_dev": _models.patch_picker_metadata,
        "hermes_cli.web_routers.config_env": _patch_config_read_scope,
        "hermes_cli.web_routers.tools": _hooks.patch_discovery_scope,
        "hermes_cli.web_routers.skills": _hooks.patch_discovery_scope,
        "hermes_cli.web_server": _on_web_server_loaded,
        "hermes_cli.web_server_lifecycle": _on_lifecycle_loaded,
    }

    def __init__(self) -> None:
        self._remaining = dict(self.TARGETS)

    def find_spec(self, fullname, path, target=None):
        callback = self._remaining.get(fullname)
        if callback is None:
            return None
        self._remaining.pop(fullname, None)
        if not self._remaining and self in sys.meta_path:
            sys.meta_path.remove(self)
        spec = None
        for finder in list(sys.meta_path):
            if finder is self:
                continue
            find_spec = getattr(finder, "find_spec", None)
            if find_spec is None:
                continue
            spec = find_spec(fullname, path, target)
            if spec is not None:
                break
        if spec is None or spec.loader is None:
            return spec
        spec.loader = _LazyHookLoader(spec.loader, callback)
        return spec


def install_gateway_perf() -> None:
    """Install the packaged venv's hooks without importing Hermes eagerly."""
    global _native_asset
    if "gateway" not in sys.argv or any(isinstance(f, _LazyPerfFinder) for f in sys.meta_path):
        return
    finder = _LazyPerfFinder()
    web = os.environ.get("HERMES_FNOS_WEB_PERF", "1") != "0"
    if web:
        _hooks.install_uvloop_if_available()
    else:
        finder._remaining.clear()
    catalog = os.environ.get("HERMES_FNOS_NATIVE_CATALOG", "1") == "1"
    static = web and os.environ.get("HERMES_FNOS_NATIVE_WEB", "0") == "1"
    try:
        import _hermes_fnos_native as bridge
        native = bridge.load_extension() if catalog or static else None
        if not catalog:
            bridge.report_once("disabled")
        elif native is None:
            bridge.report_once("fallback: extension unavailable")
        else:
            bridge.report_once("extension loaded")
            import _hermes_fnos_lowmem as lowmem
            def install_catalog(mod):
                bridge.install_catalog(mod, native, lowmem)
                if web:
                    _models.patch_picker_metadata(mod)

            finder._remaining["agent.models_dev"] = install_catalog
        if static:
            _native_asset = getattr(native, "Asset", None)
    except ImportError:
        pass
    for name in list(finder._remaining):
        mod = sys.modules.get(name)
        if mod is not None:
            finder._remaining.pop(name)(mod)
    if finder._remaining:
        sys.meta_path.insert(0, finder)
