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
import ctypes
import gc
import gzip
import hashlib
import importlib.abc
import importlib.util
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
_READ_CACHE_MAX_ENTRIES = 96
_READ_CACHE_MAX_BODY_BYTES = 4 * 1024 * 1024  # 4 MiB per cached response

_STATIC_MEM_CACHE_MAX_BYTES = max(
    0, int(float(os.environ.get("HERMES_FNOS_STATIC_MEM_MB", "6") or "6") * 1024 * 1024)
)
_STATIC_MEM_SINGLE_MAX_BYTES = 3 * 1024 * 1024  # 3 MiB per static .gz asset

_BROWSER_PROBE_TTL_S = 300.0
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Heavy catalog routes whose JSON parsing leaves temporary arena fragmentation on ARM64;
# schedule a debounced background gc.collect() + malloc_trim(0) shortly after serving them.
_HEAVY_TRIM_ROUTES: frozenset[str] = frozenset({
    "/api/model/options",
    "/api/providers/oauth",
    "/api/dashboard/plugins/catalog",
    "/api/config/schema",
})

# Routes whose cached payloads depend on config.yaml / .env / auth.json on disk.
_CONFIG_SENSITIVE_ROUTES: frozenset[str] = frozenset({
    "/api/status",
    "/api/ui-preferences",
    "/api/config",
    "/api/config/issues",
    "/api/config/schema",
    "/api/env",
    "/api/profiles",
    "/api/profiles/active",
    "/api/webapp-access/status",
    "/api/model/options",
    "/api/model/info",
    "/api/model/auxiliary",
    "/api/model/moa",
    "/api/providers/oauth",
    "/api/providers/custom-endpoints",
    "/api/delegation/routing",
    "/api/local-models/status",
    "/api/local-models/hardware",
    "/api/tools/toolsets",
    "/api/tools/terminal/backends",
    "/api/tools/computer-use/status",
    "/api/messaging/platforms",
    "/api/mcp/servers",
    "/api/audio/voice-config",
    "/api/skills",
    "/api/dashboard/plugins",
    "/api/dashboard/plugins/catalog",
})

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
    if _BOOT_API_CACHE_TTL_S <= 0 and _MODEL_API_CACHE_TTL_S <= 0:
        return 0.0
    # Pure static defaults (never changes within a process lifetime)
    if path == "/api/config/defaults":
        return max(_MODEL_API_CACHE_TTL_S, 300.0)
    # Model Settings heavy routes (live network probes, 7 MB models_dev catalog, OAuth scan)
    if path in (
        "/api/model/options",
        "/api/model/info",
        "/api/providers/oauth",
        "/api/local-models/status",
        "/api/local-models/hardware",
        "/api/tools/terminal/backends",
        "/api/tools/computer-use/status",
        "/api/tools/toolsets",
        "/api/config/schema",
        "/api/dashboard/themes",
        "/api/cron/blueprints",
    ):
        return _MODEL_API_CACHE_TTL_S
    # Settings & secondary tabs (medium TTL, config/auth mtime & write invalidated)
    if path in (
        "/api/model/auxiliary",
        "/api/model/moa",
        "/api/providers/custom-endpoints",
        "/api/delegation/routing",
        "/api/messaging/platforms",
        "/api/mcp/servers",
        "/api/audio/voice-config",
        "/api/skills",
        "/api/dashboard/plugins",
        "/api/dashboard/plugins/catalog",
        "/api/models",
        "/api/analytics/models",
    ):
        return max(_BOOT_API_CACHE_TTL_S, 30.0)
    # Fast-changing boot & config views
    if path in (
        "/api/ui-preferences",
        "/api/config",
        "/api/config/issues",
        "/api/env",
        "/api/profiles",
        "/api/profiles/active",
        "/api/webapp-access/status",
    ):
        return _BOOT_API_CACHE_TTL_S
    return 0.0


def _config_mtime_token() -> tuple[int, int, int]:
    """Cheap (~3us) mtime stamp for config.yaml + .env + auth.json so CLI/WS edits bypass cache."""
    home = os.environ.get("HERMES_HOME", "").strip()
    if not home:
        return (0, 0, 0)
    base = Path(home)
    stamps: list[int] = []
    for fname in ("config.yaml", ".env", "auth.json"):
        try:
            stamps.append(os.stat(base / fname).st_mtime_ns)
        except OSError:
            stamps.append(0)
    return (stamps[0], stamps[1], stamps[2])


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


def _resolve_precompressed_asset(web_dist: Path, path: str) -> tuple[Path, str, bytes] | None:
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
            tuple[float, tuple[int, int, int], list[tuple[bytes, bytes]], bytes, bool],
        ] = OrderedDict()
        self._inflight: dict[tuple[str, bytes, str], asyncio.Event] = {}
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
        if path is None:
            self._read_cache.clear()
            return
        for k in [key for key in self._read_cache if key[0] == path]:
            self._read_cache.pop(k, None)

    def _lookup_read_cache(
        self,
        key: tuple[str, bytes, str],
        path: str,
        now: float,
    ) -> tuple[list[tuple[bytes, bytes]], bytes, bool] | None:
        entry = self._read_cache.get(key)
        if entry is None:
            return None
        expires_at, cfg_stamp, headers, payload, is_gz = entry
        if expires_at <= now:
            self._read_cache.pop(key, None)
            return None
        if path in _CONFIG_SENSITIVE_ROUTES and cfg_stamp != _config_mtime_token():
            self._read_cache.pop(key, None)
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
        if is_gz and wants_gzip and method == "GET":
            out_body = payload
            out_headers.append((b"content-encoding", b"gzip"))
            out_headers = _append_vary_accept_encoding(out_headers)
        elif is_gz:
            out_body = b"" if method == "HEAD" else gzip.decompress(payload)
        else:
            out_body = b"" if method == "HEAD" else payload
        if method == "HEAD" and is_gz and wants_gzip:
            out_headers.append((b"content-encoding", b"gzip"))
            out_headers = _append_vary_accept_encoding(out_headers)
            content_len = len(payload)
            out_body = b""
        elif method == "HEAD" and is_gz:
            content_len = len(gzip.decompress(payload))
            out_body = b""
        else:
            content_len = len(out_body)
        out_headers.append((b"content-length", str(content_len).encode("ascii")))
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
        hit = self._lookup_read_cache(key, path, time.monotonic())
        if hit is not None:
            await self._send_cached_response(send, hit[0], hit[1], hit[2], method=method, wants_gzip=wants_gzip)
            return

        # Single-flight coalescing: concurrent polls wait on one backend execution instead
        # of piling up worker threads and starving the Python GIL on RK3566.
        inflight = self._inflight.get(key)
        if inflight is not None:
            try:
                await asyncio.wait_for(inflight.wait(), timeout=20.0)
            except TimeoutError:
                pass
            hit = self._lookup_read_cache(key, path, time.monotonic())
            if hit is not None:
                await self._send_cached_response(send, hit[0], hit[1], hit[2], method=method, wants_gzip=wants_gzip)
                return

        done = asyncio.Event()
        self._inflight[key] = done
        captured_status = 0
        captured_headers: list[tuple[bytes, bytes]] = []
        captured_chunks: list[bytes] = []
        cfg_stamp = _config_mtime_token() if path in _CONFIG_SENSITIVE_ROUTES else (0, 0, 0)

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
                while len(self._read_cache) >= _READ_CACHE_MAX_ENTRIES:
                    self._read_cache.popitem(last=False)
                self._read_cache[key] = (
                    time.monotonic() + ttl_s,
                    cfg_stamp,
                    captured_headers,
                    stored_payload,
                    should_store_gz,
                )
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
        gz_path: Path,
        media_type: str,
        cache_control: bytes,
        req_headers: list[tuple[bytes, bytes]],
    ) -> None:
        st = gz_path.stat()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}-gz"'.encode("ascii")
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

        headers = base_headers + [(b"content-length", str(st.st_size).encode("ascii"))]
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        if scope.get("method") == "HEAD":
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        # Fast-path 1: hot in-memory LRU hit (0 disk reads, 0 thread hops).
        cached = self._asset_cache.get(gz_path, st.st_mtime_ns, st.st_size)
        if cached is not None:
            await send({"type": "http.response.body", "body": cached, "more_body": False})
            return

        # Fast-path 2: single-shot read + populate memory LRU for assets <= single cap.
        if st.st_size <= _STATIC_MEM_SINGLE_MAX_BYTES:
            data = await asyncio.to_thread(gz_path.read_bytes)
            self._asset_cache.put(gz_path, st.st_mtime_ns, st.st_size, data)
            await send({"type": "http.response.body", "body": data, "more_body": False})
            return

        # Large fallback: 512 KiB chunks.
        fh = await asyncio.to_thread(gz_path.open, "rb")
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
            await asyncio.to_thread(fh.close)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        query_string = bytes(scope.get("query_string") or b"")
        req_headers = list(scope.get("headers") or [])
        wants_gzip = _accepts_gzip(req_headers)

        # Mutating API/auth calls invalidate cached read projections immediately.
        if method in _MUTATING_METHODS and (path.startswith("/api/") or path.startswith("/auth/")):
            self._invalidate_read_cache()

        # Explicit ?refresh=1 busts cached entries for this route and passes through live.
        if method in ("GET", "HEAD"):
            if _is_refresh_query(query_string):
                self._invalidate_read_cache(path)
            else:
                ttl_s = _route_cache_ttl(path)
                if ttl_s > 0:
                    await self._handle_cached_read(
                        scope,
                        receive,
                        send,
                        req_headers,
                        path=path,
                        method=method,
                        wants_gzip=wants_gzip,
                        ttl_s=ttl_s,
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


def _patch_model_info_probe() -> None:
    """Tighten /api/model/info live probe budget (5s -> 2s) and memoize results per endpoint
    for 10 minutes (invalidated on config.yaml/.env/auth.json mtime change)."""
    try:
        models_mod = importlib.import_module("hermes_cli.web_routers.models")
    except Exception:
        return

    budget_raw = os.environ.get("HERMES_FNOS_MODEL_PROBE_BUDGET_S", "2.0").strip()
    try:
        budget = float(budget_raw)
        if 0.5 <= budget <= 10.0 and hasattr(models_mod, "_MODEL_INFO_PROBE_BUDGET_S"):
            models_mod._MODEL_INFO_PROBE_BUDGET_S = budget
    except ValueError:
        pass

    orig_probe = getattr(models_mod, "_bounded_context_length_probe", None)
    if not callable(orig_probe) or getattr(orig_probe, "_fnos_cached", False):
        return

    probe_cache: dict[tuple[str, str, str, str | None, tuple[int, int, int]], tuple[float, int]] = {}
    probe_lock = threading.Lock()

    def _cached_probe(model: str, model_cfg, base_url: str, provider: str, profile=None) -> int:
        key = (str(model or ""), str(base_url or ""), str(provider or ""), profile, _config_mtime_token())
        now = time.monotonic()
        with probe_lock:
            hit = probe_cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
        val = orig_probe(model, model_cfg, base_url, provider, profile)
        with probe_lock:
            if len(probe_cache) >= 32:
                probe_cache.clear()
            probe_cache[key] = (time.monotonic() + _MODEL_PROBE_CACHE_TTL_S, val)
        return val

    _cached_probe._fnos_cached = True
    models_mod._bounded_context_length_probe = _cached_probe


def _trim_fastapi_openapi(fastapi_app) -> None:
    """Disable unused Swagger/OpenAPI JSON schema generation to save ~15-25 MiB on 4 GB NAS."""
    if os.environ.get("HERMES_FNOS_KEEP_OPENAPI", "0").strip().lower() in ("1", "true", "yes", "on"):
        return
    try:
        fastapi_app.openapi_url = None
        fastapi_app.docs_url = None
        fastapi_app.redoc_url = None
        fastapi_app.openapi_schema = None
    except Exception:
        pass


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


def _on_web_server_loaded(module) -> None:
    _patch_uvicorn_builder(module, "_build_uvicorn_server")
    app = getattr(module, "app", None)
    if app is not None:
        attach_perf_middleware(app)


def _on_lifecycle_loaded(module) -> None:
    _patch_uvicorn_builder(module, "build_listener_server")


class _LazyPerfFinder(importlib.abc.MetaPathFinder):
    TARGETS = {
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
    if "gateway" not in sys.argv or os.environ.get("HERMES_FNOS_WEB_PERF", "1") == "0":
        return
    _install_uvloop_if_available()

    lifecycle_mod = sys.modules.get("hermes_cli.web_server_lifecycle")
    if lifecycle_mod is not None:
        _on_lifecycle_loaded(lifecycle_mod)

    web_mod = sys.modules.get("hermes_cli.web_server")
    if web_mod is not None:
        _on_web_server_loaded(web_mod)

    if lifecycle_mod is not None and web_mod is not None:
        return

    if not any(isinstance(f, _LazyPerfFinder) for f in sys.meta_path):
        finder = _LazyPerfFinder()
        if lifecycle_mod is not None:
            finder._remaining.pop("hermes_cli.web_server_lifecycle", None)
        if web_mod is not None:
            finder._remaining.pop("hermes_cli.web_server", None)
        if finder._remaining:
            sys.meta_path.insert(0, finder)
