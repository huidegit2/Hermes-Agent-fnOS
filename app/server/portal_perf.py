"""Zero-CPU precompressed static serving, hot asset memory cache, full Settings/Model API
caching, headless probe short-circuiting, OpenAPI trimming, and Uvicorn/uvloop tuning for
Hermes Gateway on fnOS.

Loaded via a venv .pth hook only for the `gateway` process. Uses a one-shot
sys.meta_path hook so `hermes_cli.web_server` and `hermes_cli.web_server_lifecycle`
remain lazily imported on first use (preserving fast boot and low idle memory).
Never modifies upstream source files and survives `hermes update`.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import Context, copy_context
import ctypes
import gc
import gzip
from functools import wraps
import hashlib
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qsl
import warnings
import zlib

_PRECOMPRESS_MIMES: dict[str, str] = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
}

_PRECOMPRESS_ROOTS: tuple[tuple[str, bytes], ...] = (
    ("/assets/", b"public, max-age=31536000, immutable"),
    ("/fonts/", b"public, max-age=604800"),
    ("/fonts-terminal/", b"public, max-age=604800"),
    ("/ds-assets/", b"public, max-age=604800"),
)

_COMPRESSIBLE_CONTENT_TYPES: tuple[str, ...] = (
    "text/html",
    "text/css",
    "text/javascript",
    "application/javascript",
    "application/json",
    "image/svg+xml",
    "font/ttf",
    "font/otf",
    "text/plain",
    "application/wasm",
)

_LONG_CACHE_PREFIXES: tuple[str, ...] = (
    "/ds-assets/",
    "/fonts/",
    "/fonts-terminal/",
    "/hermes-frames/",
)

_LONG_CACHE_FILES: frozenset[str] = frozenset({
    "/hermes.png",
    "/hermes-sprite.png",
    "/apple-touch-icon.png",
    "/favicon.ico",
    "/nous-girl.png",
    "/nous-girl-dark.png",
})

_STATIC_CACHE = b"public, max-age=604800"
_GZIP_MIN_BYTES = 1024
_GZIP_LEVEL = 4
_CHUNK_SIZE = 524288  # 512 KiB reduces asyncio.to_thread hops on RK3566 by 8x

_STATUS_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_STATUS_CACHE_TTL", "4.0") or "4.0")
_BOOT_API_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_BOOT_CACHE_TTL", "15.0") or "15.0")
_MODEL_API_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_MODEL_CACHE_TTL", "60.0") or "60.0")
_MODEL_PROBE_CACHE_TTL_S = 600.0
_MODEL_PROBE_GENERATION = 0
_READ_CACHE_MAX_ENTRIES = 96
_READ_CACHE_MAX_BYTES = 12 * 1024 * 1024
_READ_CACHE_SWEEP_S = 60.0
_READ_CACHE_MAX_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB per cached response

_STATIC_MEM_CACHE_MAX_BYTES = max(
    0, int(float(os.environ.get("HERMES_FNOS_STATIC_MEM_MB", "6") or "6") * 1024 * 1024)
)
_STATIC_MEM_SINGLE_MAX_BYTES = 3 * 1024 * 1024  # 3 MiB per static .gz asset

_BROWSER_PROBE_TTL_S = 300.0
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


_TRIM_LOCK = threading.Lock()
_LAST_TRIM_TS = 0.0
_TRIM_SCHEDULED = False
_MALLOC_TRIM_FN = None
_MALLOC_TRIM_PROBED = False


def _get_malloc_trim():
    global _MALLOC_TRIM_FN, _MALLOC_TRIM_PROBED
    if _MALLOC_TRIM_PROBED:
        return _MALLOC_TRIM_FN
    _MALLOC_TRIM_PROBED = True
    if sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL("libc.so.6")
            fn = libc.malloc_trim
            fn.argtypes = [ctypes.c_size_t]
            fn.restype = ctypes.c_int
            _MALLOC_TRIM_FN = fn
        except Exception:
            _MALLOC_TRIM_FN = None
    return _MALLOC_TRIM_FN


def _schedule_post_heavy_trim(delay_s: float = 2.0, min_interval_s: float = 15.0) -> None:
    """Debounced background gc.collect() + malloc_trim(0) after heavy JSON catalog builds."""
    global _TRIM_SCHEDULED
    now = time.monotonic()
    with _TRIM_LOCK:
        if _TRIM_SCHEDULED or (now - _LAST_TRIM_TS) < min_interval_s:
            return
        _TRIM_SCHEDULED = True

    def _run() -> None:
        global _LAST_TRIM_TS, _TRIM_SCHEDULED
        try:
            time.sleep(delay_s)
            gc.collect()
            fn = _get_malloc_trim()
            if fn is not None:
                fn(0)
        except Exception:
            pass
        finally:
            with _TRIM_LOCK:
                _LAST_TRIM_TS = time.monotonic()
                _TRIM_SCHEDULED = False

    threading.Thread(target=_run, name="hermes-fnos-trim", daemon=True).start()


def _get_header(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
    target = name.lower()
    for k, v in headers:
        if k.lower() == target:
            return v
    return b""


def _has_header(headers: list[tuple[bytes, bytes]], name: bytes) -> bool:
    target = name.lower()
    return any(k.lower() == target for k, _ in headers)


def _accepts_gzip(headers: list[tuple[bytes, bytes]]) -> bool:
    ae = _get_header(headers, b"accept-encoding").decode("latin-1", errors="ignore").lower()
    for part in ae.split(","):
        token = part.strip()
        if not token:
            continue
        encoding, _, params = token.partition(";")
        if encoding.strip() != "gzip":
            continue
        if "q=0" in params.replace(" ", ""):
            q_val = params.replace(" ", "").split("q=", 1)[1].split(";", 1)[0]
            try:
                if float(q_val) <= 0:
                    return False
            except ValueError:
                pass
        return True
    return False


def _append_vary_accept_encoding(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    found = False
    for k, v in headers:
        if k.lower() == b"vary":
            found = True
            vals = [x.strip() for x in v.decode("latin-1", errors="ignore").split(",") if x.strip()]
            if not any(x.lower() == "accept-encoding" for x in vals):
                vals.append("Accept-Encoding")
            out.append((k, ", ".join(vals).encode("latin-1")))
        else:
            out.append((k, v))
    if not found:
        out.append((b"vary", b"Accept-Encoding"))
    return out


def _is_compressible_type(content_type: bytes) -> bool:
    if not content_type:
        return False
    base = content_type.decode("latin-1", errors="ignore").split(";", 1)[0].strip().lower()
    if base == "text/event-stream":
        return False
    return base in _COMPRESSIBLE_CONTENT_TYPES


def _should_add_static_cache(path: str) -> bool:
    if path in _LONG_CACHE_FILES:
        return True
    return any(path.startswith(p) for p in _LONG_CACHE_PREFIXES)


def _gzip_bytes(raw: bytes) -> bytes:
    comp = zlib.compressobj(level=_GZIP_LEVEL, method=zlib.DEFLATED, wbits=16 + zlib.MAX_WBITS)
    return comp.compress(raw) + comp.flush()


_native_asset = None


def _resolve_precompressed_asset(web_dist: Path, path: str):
    matched_prefix = ""
    cache_control = b""
    for prefix, cc in _PRECOMPRESS_ROOTS:
        if path.startswith(prefix):
            matched_prefix = prefix
            cache_control = cc
            break
    if not matched_prefix:
        return None
    rel = path[len(matched_prefix):]
    if not rel or ".." in rel or "\\" in rel or "\x00" in rel:
        return None
    suffix = Path(rel).suffix.lower()
    media_type = _PRECOMPRESS_MIMES.get(suffix)
    if not media_type:
        return None
    sub_dir = matched_prefix.strip("/")
    if _native_asset is not None:
        try:
            asset = _native_asset.resolve(web_dist, path[1:])
            return (asset, media_type, cache_control) if asset is not None else None
        except (AttributeError, TypeError, RuntimeError, OSError):
            pass  # Incompatible extension: keep the Python serving path.
    try:
        root_dir = (web_dist / sub_dir).resolve()
        orig = (root_dir / rel).resolve()
        gz = (root_dir / (rel + ".gz")).resolve()
    except OSError:
        return None
    if not orig.is_relative_to(root_dir) or not gz.is_relative_to(root_dir):
        return None
    try:
        orig_st = orig.stat()
        gz_st = gz.stat()
    except OSError:
        return None
    if not orig.is_file() or not gz.is_file() or gz_st.st_mtime < orig_st.st_mtime:
        return None
    return gz, media_type, cache_control


class _HotAssetCache:
    """Bounded in-memory LRU cache for precompressed static .gz assets.

    Validates (mtime_ns, size) against stat on lookup so upgrades/hermes update
    never serve stale bytes while avoiding disk reads and threadpool hops on hits.
    """

    def __init__(self, max_bytes: int, single_max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._single_max_bytes = single_max_bytes
        self._total_bytes = 0
        # path_str -> (mtime_ns, size, data)
        self._entries: OrderedDict[str, tuple[int, int, bytes]] = OrderedDict()
        self._last_used = 0.0

    def prune_idle(self) -> None:
        if self._entries and time.monotonic() - self._last_used >= 300:
            self._entries.clear()
            self._total_bytes = 0

    def get(self, gz_path: Path, mtime_ns: int, size: int) -> bytes | None:
        if self._max_bytes <= 0 or size > self._single_max_bytes:
            return None
        key = str(gz_path)
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[0] != mtime_ns or entry[1] != size:
            self._total_bytes -= len(entry[2])
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        self._last_used = time.monotonic()
        return entry[2]

    def put(self, gz_path: Path, mtime_ns: int, size: int, data: bytes) -> None:
        if self._max_bytes <= 0 or len(data) > self._single_max_bytes or len(data) > self._max_bytes:
            return
        key = str(gz_path)
        old = self._entries.pop(key, None)
        if old is not None:
            self._total_bytes -= len(old[2])
        while self._entries and (self._total_bytes + len(data)) > self._max_bytes:
            _, evicted = self._entries.popitem(last=False)
            self._total_bytes -= len(evicted[2])
        self._entries[key] = (mtime_ns, size, data)
        self._total_bytes += len(data)
        self._last_used = time.monotonic()

    def __bool__(self) -> bool:
        return bool(self._entries)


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
        self._asset_cache = _HotAssetCache(_STATIC_MEM_CACHE_MAX_BYTES, _STATIC_MEM_SINGLE_MAX_BYTES)

    def _read_cache_key(self, scope, req_headers: list[tuple[bytes, bytes]]) -> tuple[str, bytes, str]:
        # Scope strictly by auth credentials + Host so signed-out and signed-in / loopback vs LAN
        # callers can never share cached projections.
        h = hashlib.sha256()
        for hdr_name in (b"cookie", b"authorization", b"x-hermes-session-token", b"host", b"x-forwarded-host"):
            h.update(hdr_name)
            h.update(b":")
            h.update(_get_header(req_headers, hdr_name))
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
        now = time.monotonic()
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
        self._read_cache[key] = (time.monotonic() + ttl_s, stamp, headers, payload, is_gz)
        self._schedule_sweep()

    def _lookup_read_cache(self, key, stamp: _ConfigStamp):
        entry = self._read_cache.get(key)
        if entry is None:
            return None
        expires_at, cfg_stamp, headers, payload, is_gz = entry
        if expires_at <= time.monotonic() or cfg_stamp != stamp:
            del self._read_cache[key]
            return None
        self._read_cache.move_to_end(key)
        return headers, payload, is_gz

    async def _send_cached_response(
        self,
        send,
        headers: list[tuple[bytes, bytes]],
        payload: bytes,
        is_gz: bool,
        *,
        method: str,
        wants_gzip: bool,
    ) -> None:
        out_headers = [kv for kv in headers if kv[0].lower() not in (b"content-length", b"content-encoding")]
        if is_gz:
            out_headers = _append_vary_accept_encoding(out_headers)
            if wants_gzip:
                out_headers.append((b"content-encoding", b"gzip"))
            else:
                payload = gzip.decompress(payload)
        out_headers.append((b"content-length", str(len(payload)).encode("ascii")))
        out_body = b"" if method == "HEAD" else payload
        await send({"type": "http.response.start", "status": 200, "headers": out_headers})
        await send({"type": "http.response.body", "body": out_body, "more_body": False})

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
        deadline = time.monotonic() + 20.0
        while True:
            cfg_stamp = _config_mtime_token(profile)
            if cfg_stamp is None:
                await self.app(scope, receive, send)
                return
            hit = self._lookup_read_cache(key, cfg_stamp)
            if hit is not None:
                await self._send_cached_response(send, *hit, method=method, wants_gzip=wants_gzip)
                return
            # A cold HEAD may have no body; it must never seed an empty GET entry.
            if method == "HEAD":
                await self.app(scope, receive, send)
                return
            inflight = self._inflight.get(key)
            if inflight is None:
                break
            try:
                await asyncio.wait_for(inflight.wait(), timeout=deadline - time.monotonic())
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
                and not _has_header(captured_headers, b"content-encoding")
                and not _has_header(captured_headers, b"set-cookie")
            )
            if cacheable:
                content_type = _get_header(captured_headers, b"content-type")
                should_store_gz = len(raw_body) >= _GZIP_MIN_BYTES and _is_compressible_type(content_type)
                stored_payload = _gzip_bytes(raw_body) if should_store_gz else raw_body
                if self._inflight.get(key) is done:
                    if path == "/api/model/info" and not _model_info_resolved(raw_body):
                        # Briefly coalesce parallel reads, then expose late probe results.
                        ttl_s = min(ttl_s, 1.0)
                    self._store_read(key, ttl_s, cfg_stamp, captured_headers, stored_payload, should_store_gz)
                await self._send_cached_response(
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

    async def _serve_precompressed(
        self,
        scope,
        send,
        source,
        media_type: str,
        cache_control: bytes,
        req_headers: list[tuple[bytes, bytes]],
    ) -> None:
        native = not isinstance(source, Path)
        if native:
            # The Rust resolver pins the opened inode across an app update.
            size, mtime, key = source.size, source.mtime_ns, source.identity
        else:
            st = source.stat()
            size, mtime, key = st.st_size, st.st_mtime_ns, source
        etag = f'"{mtime:x}-{size:x}-gz"'.encode("ascii")
        inm = _get_header(req_headers, b"if-none-match")
        base_headers = [
            (b"content-type", media_type.encode("ascii")),
            (b"content-encoding", b"gzip"),
            (b"cache-control", cache_control),
            (b"vary", b"Accept-Encoding"),
            (b"etag", etag),
        ]
        if inm and (inm.strip() == etag or etag in inm):
            await send({"type": "http.response.start", "status": 304, "headers": base_headers})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        headers = base_headers + [(b"content-length", str(size).encode("ascii"))]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        if scope.get("method") == "HEAD":
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        # Fast-path 1: hot in-memory LRU hit (0 disk reads, 0 thread hops).
        cached = self._asset_cache.get(key, mtime, size)
        if cached is not None:
            await send({"type": "http.response.body", "body": cached, "more_body": False})
            return

        # Fast-path 2: single-shot read + populate memory LRU for assets <= single cap.
        if size <= _STATIC_MEM_SINGLE_MAX_BYTES:
            if native:
                data = await asyncio.to_thread(source.read, size)
            else:
                data = await asyncio.to_thread(source.read_bytes)
            self._asset_cache.put(key, mtime, size, data)
            self._schedule_sweep()
            await send({"type": "http.response.body", "body": data, "more_body": False})
            return

        # Large fallback: 512 KiB chunks.
        fh = source if native else await asyncio.to_thread(source.open, "rb")
        try:
            chunk = await asyncio.to_thread(fh.read, _CHUNK_SIZE)
            if not chunk:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                return
            while chunk:
                next_chunk = await asyncio.to_thread(fh.read, _CHUNK_SIZE)
                await send({"type": "http.response.body", "body": chunk, "more_body": bool(next_chunk)})
                chunk = next_chunk
        finally:
            if not native:
                await asyncio.to_thread(fh.close)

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
            global _MODEL_PROBE_GENERATION
            target = path if refresh or (method, path) in _SCOPED_WRITES else None
            # Ordinary writes invalidate HTTP projections. Probe keys also track
            # profile file changes, so unrelated POSTs need not trigger network I/O.
            if refresh and path in _MODEL_REFRESH_PATHS:
                _MODEL_PROBE_GENERATION += 1
            self._invalidate_read_cache(target)
            try:
                await self._serve_http(scope, receive, send, method, path, bypass=True)
            finally:
                # A read started during a slow write can still have seen pre-commit data.
                if refresh and path == "/api/model/options":
                    _MODEL_PROBE_GENERATION += 1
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
        wants_gzip = _accepts_gzip(req_headers)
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
            and not _has_header(req_headers, b"range")
            and not (path.endswith(".css") and bool(_get_header(req_headers, b"x-forwarded-prefix").strip()))
        ):
            web_dist = self._web_dist()
            if web_dist is not None:
                match = _resolve_precompressed_asset(web_dist, path)
                if match is not None:
                    gz_path, media_type, cache_control = match
                    await self._serve_precompressed(scope, send, gz_path, media_type, cache_control, req_headers)
                    return

        # Response-side: inject long-lived Cache-Control for static images/fonts + dynamic GZip.
        initial_message: dict | None = None
        compressor = None
        should_gzip = False
        started = False

        async def send_wrapper(message: dict) -> None:
            nonlocal initial_message, compressor, should_gzip, started
            msg_type = message.get("type")

            if msg_type == "http.response.start":
                status = int(message.get("status", 200))
                headers = list(message.get("headers") or [])

                if (
                    status == 200
                    and method in ("GET", "HEAD")
                    and _should_add_static_cache(path)
                    and not _has_header(headers, b"cache-control")
                ):
                    headers.append((b"cache-control", _STATIC_CACHE))

                content_type = _get_header(headers, b"content-type")
                content_length_raw = _get_header(headers, b"content-length")
                too_small = False
                if content_length_raw:
                    try:
                        too_small = int(content_length_raw) < _GZIP_MIN_BYTES
                    except ValueError:
                        too_small = False

                should_gzip = (
                    wants_gzip
                    and method == "GET"
                    and status == 200
                    and not too_small
                    and not _has_header(headers, b"content-encoding")
                    and _is_compressible_type(content_type)
                )

                message = {**message, "headers": headers}
                if should_gzip:
                    initial_message = message
                    return
                started = True
                await send(message)
                return

            if msg_type == "http.response.body" and should_gzip:
                body = message.get("body", b"") or b""
                more_body = bool(message.get("more_body", False))

                if not started:
                    assert initial_message is not None
                    headers = list(initial_message.get("headers") or [])
                    # Single-shot response below threshold: send uncompressed without extra CPU.
                    if not more_body and len(body) < _GZIP_MIN_BYTES:
                        started = True
                        await send(initial_message)
                        await send(message)
                        return

                    headers = [kv for kv in headers if kv[0].lower() != b"content-length"]
                    headers.append((b"content-encoding", b"gzip"))
                    headers = _append_vary_accept_encoding(headers)
                    compressor = zlib.compressobj(level=_GZIP_LEVEL, method=zlib.DEFLATED, wbits=16 + zlib.MAX_WBITS)
                    compressed = compressor.compress(body)
                    if not more_body:
                        compressed += compressor.flush()
                        headers.append((b"content-length", str(len(compressed)).encode("ascii")))
                    started = True
                    await send({**initial_message, "headers": headers})
                    await send({"type": "http.response.body", "body": compressed, "more_body": more_body})
                    return

                assert compressor is not None
                compressed = compressor.compress(body) if body else b""
                if not more_body:
                    compressed += compressor.flush()
                if compressed or not more_body:
                    await send({"type": "http.response.body", "body": compressed, "more_body": more_body})
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)
        if path in _HEAVY_TRIM_ROUTES:
            _schedule_post_heavy_trim()


def _should_shortcircuit_browser_scan() -> bool:
    """Headless fnOS NAS has no desktop Chromium browser; default to instant short-circuit.

    Set HERMES_FNOS_BROWSER_SCAN=1 (or run under a desktop DISPLAY/WAYLAND_DISPLAY) to re-enable.
    """
    explicit = os.environ.get("HERMES_FNOS_BROWSER_SCAN", "").strip().lower()
    if explicit in ("1", "true", "yes", "on"):
        return False
    if explicit in ("0", "false", "no", "off"):
        return True
    return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _patch_status_helpers() -> None:
    """Short-circuit (or cache) headless-invariant Chromium browser scanning on ARM64 NAS."""
    targets = []
    for mod_name in ("hermes_cli.web_routers.status", "hermes_cli.browser_connect"):
        try:
            targets.append(importlib.import_module(mod_name))
        except Exception:
            continue
    if not targets:
        return

    shortcircuit = _should_shortcircuit_browser_scan()

    for mod in targets:
        orig_blocker = getattr(mod, "real_profile_blocker", None)
        if not callable(orig_blocker) or getattr(orig_blocker, "_fnos_patched", False):
            continue

        if shortcircuit:
            def _headless_real_profile_blocker(*args, _orig=orig_blocker, **kwargs):
                if args or kwargs:
                    return _orig(*args, **kwargs)
                return "no_default_browser"

            _headless_real_profile_blocker._fnos_patched = True
            _headless_real_profile_blocker._fnos_shortcircuit = True
            mod.real_profile_blocker = _headless_real_profile_blocker
        else:
            cache: dict[str, object] = {"ts": 0.0, "val": None, "set": False}
            lock = threading.Lock()

            def _cached_real_profile_blocker(*args, _orig=orig_blocker, _cache=cache, _lock=lock, **kwargs):
                if args or kwargs:
                    return _orig(*args, **kwargs)
                now = time.monotonic()
                if _cache["set"] and (now - float(_cache["ts"])) < _BROWSER_PROBE_TTL_S:
                    return _cache["val"]
                with _lock:
                    now = time.monotonic()
                    if _cache["set"] and (now - float(_cache["ts"])) < _BROWSER_PROBE_TTL_S:
                        return _cache["val"]
                    val = _orig()
                    _cache["val"] = val
                    _cache["ts"] = time.monotonic()
                    _cache["set"] = True
                    return val

            _cached_real_profile_blocker._fnos_patched = True
            mod.real_profile_blocker = _cached_real_profile_blocker


def _patch_model_info_read(module) -> None:
    """Avoid queuing model/info behind unrelated catalog and settings operations."""
    original = getattr(module, "_load_config_scoped", None)
    scope = getattr(module, "_config_profile_scope", None)
    code = getattr(original, "__code__", None)
    if (not callable(scope) or not callable(getattr(module, "load_config", None))
            or getattr(code, "co_names", ()) != ("_profile_scope", "load_config")
            or code.co_argcount != 1 or code.co_kwonlyargcount):
        return

    @wraps(original)
    def read(profile):
        with scope(profile):
            return module.load_config()

    module._load_config_scoped = read


# REST and WebSocket pickers call the same synchronous inventory builder.
# Thread-local state cannot propagate to background pricing refreshes.
_picker = threading.local()


def _patch_picker_inventory(module) -> None:
    build = getattr(module, "build_model_options_payload", None)
    if not callable(build) or getattr(build, "_fnos_picker", False):
        return

    @wraps(build)
    def wrapped(*args, **kwargs):
        previous = getattr(_picker, "current", None)
        normal = not (kwargs.get("refresh") or kwargs.get("picker_usage"))
        _picker.current = ({}, {}) if normal else None
        start = time.monotonic()
        try:
            return build(*args, **kwargs)
        finally:
            _picker.current = previous
            elapsed = time.monotonic() - start
            if elapsed >= 0.5:
                kind = "usage" if kwargs.get("picker_usage") else "open" if normal else "refresh"
                _connection_log(f"picker_ms={round(elapsed * 1000)} kind={kind}")

    wrapped._fnos_picker = True
    module.build_model_options_payload = wrapped


def _patch_picker_metadata(module) -> None:
    """Reuse provider-to-catalog aliases for one immutable picker config snapshot."""
    resolve = getattr(module, "_models_dev_id", None)
    if not callable(resolve) or getattr(resolve, "_fnos_picker", False):
        return

    @wraps(resolve)
    def lookup(provider, *, config=None):
        current = getattr(_picker, "current", None)
        if current is None or config is None or not isinstance(provider, str):
            return resolve(provider, config=config)
        registry_key = getattr(sys.modules.get("providers"), "bound_registry_key", None)
        if not callable(registry_key):
            return resolve(provider, config=config)
        # Registration and plugin rescans change the generation. A different
        # profile must never inherit the catalog alias of the launch home.
        key = registry_key(), provider
        memo = current[0]
        hit = memo.get(key)
        if hit is not None and hit[0] is config:
            return hit[1]
        result = resolve(provider, config=config)
        memo[key] = config, result
        return result

    lookup._fnos_picker = True
    module._models_dev_id = lookup


def _patch_picker_providers(module) -> None:
    # The overlay and canonical passes both examine absent providers. Reuse
    # negative display checks only; never cache an authorization or a pool.
    check = getattr(module, "_credential_pool_is_usable", None)
    if not callable(check) or getattr(check, "_fnos_picker", False):
        return

    @wraps(check)
    def usable(provider, **kwargs):
        current = getattr(_picker, "current", None)
        if (current is None or kwargs != {"for_picker": True} or not isinstance(provider, str)):
            return check(provider, **kwargs)
        scope = getattr(sys.modules.get("agent.secret_scope"), "current_secret_scope", None)
        stamp = _config_mtime_token()
        if not callable(scope) or not stamp or not stamp[0]:
            return check(provider, **kwargs)
        owner = scope()
        missing = current[1]
        key = stamp, provider
        if key in missing and missing[key] is owner:
            return False
        result = check(provider, **kwargs)
        if result is False:
            missing[key] = owner
        return result

    usable._fnos_picker = True
    module._credential_pool_is_usable = usable

    discover = getattr(module, "_discover_endpoint_models", None)
    if not callable(discover):
        return

    @wraps(discover)
    def discover_for_picker(*args, **kwargs):
        # Use upstream's 1.5s discovery timeout only when saved models are
        # available as a fallback. Refresh and empty catalogs keep the full 5s.
        if (getattr(_picker, "current", None) is not None and len(args) == 4
                and args[3] is True and kwargs.get("probe_live") is True
                and kwargs.get("fast_custom_probe") is False):
            kwargs["fast_custom_probe"] = True
        return discover(*args, **kwargs)

    module._discover_endpoint_models = discover_for_picker


def _patch_model_info_probe() -> None:
    """Let quick lookups finish inline; retain slow results for the next model-info read."""
    try:
        models_mod = importlib.import_module("hermes_cli.web_routers.models")
    except Exception:
        return

    orig_probe = getattr(models_mod, "_bounded_context_length_probe", None)
    if not callable(orig_probe) or getattr(orig_probe, "_fnos_cached", False):
        return
    # Keep the old bounded path for unresolvable profiles and upstream versions
    # without a separate resolver. Never wrap a timed-out Future in another pool.
    resolver = getattr(models_mod, "_context_length_with_endpoint_key", None)
    if callable(resolver):
        import inspect
        try:
            inspect.signature(resolver).bind("model", {}, "url", "provider", None)
        except (TypeError, ValueError):
            resolver = None  # Upstream changed its private helper; keep the bounded API.
    try:
        budget = float(os.environ.get("HERMES_FNOS_MODEL_PROBE_BUDGET_S", ""))
    except ValueError:
        budget = 0.0
    if not 0.01 <= budget <= 10.0:
        budget = 0.08 if callable(resolver) and _MODEL_API_CACHE_TTL_S > 0 else 2.0
    if hasattr(models_mod, "_MODEL_INFO_PROBE_BUDGET_S"):
        models_mod._MODEL_INFO_PROBE_BUDGET_S = budget
    if _MODEL_API_CACHE_TTL_S <= 0:
        return

    from concurrent.futures import Future, TimeoutError as ProbeTimeout
    cache = OrderedDict()
    pending = {}
    lock = threading.Lock()

    def run(key, future, args):
        value = 0
        try:
            result = (resolver if callable(resolver) else orig_probe)(*args)
            if isinstance(result, int) and result > 0:
                value = result
        except Exception:
            # Same unknown value as the route. Do not log endpoint URLs or credentials.
            pass
        finally:
            with lock:
                pending.pop(key, None)
                if key[0] == _MODEL_PROBE_GENERATION:
                    ttl = _MODEL_PROBE_CACHE_TTL_S if value else 5.0
                    cache[key] = (time.monotonic() + ttl, value)
                    if len(cache) > 32:
                        cache.popitem(last=False)
            future.set_result(value)

    def _cached_probe(model: str, model_cfg, base_url: str, provider: str, profile=None) -> int:
        stamp = _config_mtime_token(profile)
        if stamp is None:
            return orig_probe(model, model_cfg, base_url, provider, profile)
        # A refresh gets a new generation. A changed profile/config gets a new
        # stamp, even while an old worker is still resolving its endpoint.
        key = (_MODEL_PROBE_GENERATION, str(model or ""), str(base_url or ""),
               str(provider or ""), profile, stamp)
        with lock:
            hit = cache.get(key)
            if hit is not None and hit[0] > time.monotonic():
                cache.move_to_end(key)
                return hit[1]
            future = pending.get(key)
            leader = future is None
            if leader:
                if len(pending) >= 2:
                    return 0  # No queue of stale profile contexts on a small NAS.
                future = pending[key] = Future()
        if leader:
            args = (model, model_cfg, base_url, provider, profile)
            if not callable(resolver):
                run(key, future, args)
            else:
                try:
                    threading.Thread(target=copy_context().run, args=(run, key, future, args),
                                     name="fnos-model-probe", daemon=True).start()
                except RuntimeError:
                    with lock:
                        pending.pop(key, None)
                    future.set_result(0)
        try:
            return future.result(timeout=budget)
        except ProbeTimeout:
            return 0

    _cached_probe._fnos_cached = True
    models_mod._bounded_context_length_probe = _cached_probe


def _trim_fastapi_openapi(fastapi_app) -> None:
    """Disable unused Swagger/OpenAPI JSON schema generation to save ~15-25 MiB on 4 GB NAS."""
    if os.environ.get("HERMES_FNOS_KEEP_OPENAPI", "0").strip().lower() in ("1", "true", "yes", "on"):
        return
    # FastAPI.setup() already registered these routes before the gateway hook ran.
    # Match both name and configured path so user-defined routes are not removed.
    docs = {
        "openapi": fastapi_app.openapi_url,
        "swagger_ui_html": fastapi_app.docs_url,
        "swagger_ui_redirect": getattr(fastapi_app, "swagger_ui_oauth2_redirect_url", None),
        "redoc_html": fastapi_app.redoc_url,
    }
    routes = getattr(fastapi_app, "routes", [])
    routes[:] = [route for route in routes if not (
        getattr(route, "path", None) and docs.get(getattr(route, "name", None)) == route.path
    )]
    fastapi_app.openapi_url = None
    fastapi_app.docs_url = None
    fastapi_app.redoc_url = None
    fastapi_app.openapi_schema = None


def _tune_uvicorn_config(config) -> None:
    """Apply LAN-optimized Uvicorn settings on low-power ARM64 NAS without touching upstream files.

    - Disable ws_per_message_deflate by default (upstream notes per-frame zlib on the event loop
      is the largest single CPU cost under streaming token load; set HERMES_FNOS_WS_DEFLATE=1
      for slow WAN links).
    - Bump timeout_keep_alive from 5s to 60s (HERMES_FNOS_KEEPALIVE_S) to reuse TCP sockets
      and avoid repeated LAN/Wi-Fi handshakes.
    """
    ws_deflate_env = os.environ.get("HERMES_FNOS_WS_DEFLATE", "0").strip().lower()
    if ws_deflate_env in ("0", "false", "no", "off"):
        try:
            config.ws_per_message_deflate = False
        except Exception:
            pass

    keepalive_raw = os.environ.get("HERMES_FNOS_KEEPALIVE_S", "60").strip()
    if keepalive_raw:
        try:
            keepalive_s = int(keepalive_raw)
            if keepalive_s > 0:
                config.timeout_keep_alive = keepalive_s
        except (ValueError, Exception):
            pass


def _patch_uvicorn_builder(module, fn_name: str) -> bool:
    orig = getattr(module, fn_name, None)
    if not callable(orig) or getattr(orig, "_fnos_tuned", False):
        return False

    def _wrapped(*args, **kwargs):
        result = orig(*args, **kwargs)
        if isinstance(result, tuple) and len(result) >= 1:
            _tune_uvicorn_config(result[0])
        return result

    _wrapped._fnos_tuned = True
    setattr(module, fn_name, _wrapped)
    return True


def _prewarm_modules_background() -> None:
    """Pre-import heavy WS/MCP/config modules in a daemon thread so the first browser connect
    doesn't stall on cold imports."""
    def _load() -> None:
        time.sleep(1.0)
        for mod_name in ("tui_gateway.ws", "hermes_cli.mcp_startup", "hermes_cli.config"):
            try:
                if mod_name not in sys.modules:
                    importlib.import_module(mod_name)
            except Exception:
                pass
        try:
            cfg_mod = sys.modules.get("hermes_cli.config")
            load_cfg = getattr(cfg_mod, "load_config", None) if cfg_mod else None
            if callable(load_cfg):
                load_cfg()
        except Exception:
            pass

    threading.Thread(target=_load, name="hermes-fnos-ws-prewarm", daemon=True).start()


def attach_perf_middleware(fastapi_app) -> bool:
    """Idempotently attach FnOSWebPerfMiddleware to a FastAPI app."""
    if getattr(fastapi_app.state, "_fnos_web_perf_attached", False):
        return False
    fastapi_app.add_middleware(FnOSWebPerfMiddleware, fastapi_app=fastapi_app)
    fastapi_app.state._fnos_web_perf_attached = True
    _trim_fastapi_openapi(fastapi_app)
    _patch_status_helpers()
    _patch_model_info_probe()
    _prewarm_modules_background()
    return True


def _install_uvloop_if_available() -> bool:
    """Activate libuv-backed uvloop event loop policy when available on POSIX."""
    if sys.platform == "win32":
        return False
    if os.environ.get("HERMES_FNOS_UVLOOP", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    try:
        import uvloop  # type: ignore[import-not-found]
    except Exception:
        return False
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            uvloop.install()
        return True
    except Exception:
        return False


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


def _patch_config_read_scope(module) -> None:
    """Keep GET /api/config out of long tool-discovery critical sections."""
    locked = getattr(module, "scoped_to_thread", None)
    readonly = getattr(module, "config_scoped_to_thread", None)
    if not callable(locked) or not callable(readonly) or getattr(locked, "_fnos_patched", False):
        return
    # FastAPI already holds the endpoint. This module also uses the helper for
    # writes: select only the exact GET callback. Unknown versions keep the lock.
    handler = getattr(getattr(module, "get_config", None), "__code__", None)
    reads = [code for code in getattr(handler, "co_consts", ())
             if getattr(code, "co_name", None) == "<lambda>"
             and code.co_names == ("_normalize_config_for_web", "load_config", "read_raw_config")
             and code.co_freevars == ("include_defaults",)]
    if len(reads) != 1:
        return
    read_code = reads[0]

    async def scoped(profile, fn):
        # Both helpers bind home and secrets in the worker. Only the original
        # additionally holds _SKILLS_PROFILE_LOCK while executing the callback.
        helper = readonly if getattr(fn, "__code__", None) is read_code else locked
        return await helper(profile, fn)

    scoped._fnos_patched = True
    module.scoped_to_thread = scoped


def _patch_discovery_scope(module) -> None:
    """Keep read-only catalog scans from blocking model and cwd reads behind the write lock."""
    locked = getattr(module, "_profile_scope", None)
    if not callable(locked) or getattr(locked, "_fnos_patched", False):
        return
    from hermes_cli.web_server_profiles import _config_profile_scope

    # Only these two workers are pure projections. The same modules also edit
    # settings: never change the shared scope or select by request URL alone.
    if module.__name__ == "hermes_cli.web_routers.tools":
        endpoint, worker = "get_toolsets", "_read"
        names = ("_profile_scope", "load_config")
        captures = ("_get_effective_configurable_toolsets", "_get_platform_tools",
                    "_toolset_configuration_platform", "_toolset_has_keys",
                    "get_nous_subscription_features", "profile")
    else:
        endpoint, worker = "get_skills", "_run"
        names = ("_profile_scope", "load_config", "_locked_index", "get")
        captures = ("_external_skill_names", "_read_bundled_names", "_read_hub_installed_names",
                    "activity_count", "find_all_skills", "get_disabled_skills", "load_usage", "profile")
    handler = getattr(getattr(module, endpoint, None), "__code__", None)
    matches = [code for code in getattr(handler, "co_consts", ())
               if getattr(code, "co_name", None) == worker and code.co_names == names
               and code.co_freevars == captures]
    if len(matches) != 1 or not callable(_config_profile_scope):
        return
    read_code = matches[0]

    def scoped(*args, **kwargs):
        if sys._getframe(1).f_code is read_code:
            return _config_profile_scope(*args, **kwargs)
        return locked(*args, **kwargs)

    scoped._fnos_patched = True
    module._profile_scope = scoped


def _on_web_server_loaded(module) -> None:
    _patch_uvicorn_builder(module, "_build_uvicorn_server")
    app = getattr(module, "app", None)
    if app is not None:
        attach_perf_middleware(app)


def _on_lifecycle_loaded(module) -> None:
    _patch_uvicorn_builder(module, "build_listener_server")


class _LazyPerfFinder(importlib.abc.MetaPathFinder):
    TARGETS = {
        "hermes_cli.web_routers.models": _patch_model_info_read,
        "hermes_cli.inventory": _patch_picker_inventory,
        "hermes_cli.model_switch_providers": _patch_picker_providers,
        "agent.models_dev": _patch_picker_metadata,
        "hermes_cli.web_routers.config_env": _patch_config_read_scope,
        "hermes_cli.web_routers.tools": _patch_discovery_scope,
        "hermes_cli.web_routers.skills": _patch_discovery_scope,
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
    """Called by the packaged virtualenv .pth hook. Zero eager import overhead."""
    global _native_asset
    if "gateway" not in sys.argv or any(isinstance(f, _LazyPerfFinder) for f in sys.meta_path):
        return
    finder = _LazyPerfFinder()
    web = os.environ.get("HERMES_FNOS_WEB_PERF", "1") != "0"
    if web:
        _install_uvloop_if_available()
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
                    _patch_picker_metadata(mod)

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
