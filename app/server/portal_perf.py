"""Zero-CPU precompressed static serving, dynamic GZip, and asset caching for Hermes Gateway on fnOS.

Loaded via a venv .pth hook only for the `gateway` process. Uses a one-shot
sys.meta_path hook so `hermes_cli.web_server` remains lazily imported on first
request (preserving fast boot and low idle memory). Never modifies upstream
source files and survives `hermes update`.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.abc
import importlib.util
import os
from pathlib import Path
import sys
import threading
import time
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

_IMMUTABLE_CACHE = b"public, max-age=31536000, immutable"
_STATIC_CACHE = b"public, max-age=604800"
_GZIP_MIN_BYTES = 1024
_GZIP_LEVEL = 4
_CHUNK_SIZE = 65536
_STATUS_CACHE_TTL_S = float(os.environ.get("HERMES_FNOS_STATUS_CACHE_TTL", "4.0") or "4.0")
_STATUS_CACHE_MAX_ENTRIES = 16
_BROWSER_PROBE_TTL_S = 300.0
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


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


def _resolve_precompressed_asset(web_dist: Path, path: str) -> tuple[Path, str] | None:
    if not path.startswith("/assets/"):
        return None
    rel = path[len("/assets/"):]
    if not rel or ".." in rel or "\\" in rel or "\x00" in rel:
        return None
    suffix = Path(rel).suffix.lower()
    media_type = _PRECOMPRESS_MIMES.get(suffix)
    if not media_type:
        return None
    try:
        assets_root = (web_dist / "assets").resolve()
        orig = (assets_root / rel).resolve()
        gz = (assets_root / (rel + ".gz")).resolve()
    except OSError:
        return None
    if not orig.is_relative_to(assets_root) or not gz.is_relative_to(assets_root):
        return None
    try:
        orig_st = orig.stat()
        gz_st = gz.stat()
    except OSError:
        return None
    if not orig.is_file() or not gz.is_file() or gz_st.st_mtime < orig_st.st_mtime:
        return None
    return gz, media_type


class FnOSWebPerfMiddleware:
    """ASGI middleware: zero-CPU precompressed /assets/*.gz, static Cache-Control, dynamic GZip,
    and auth-scoped single-flight TTL caching for /api/status to prevent GIL starvation on ARM64 NAS."""

    def __init__(self, app, fastapi_app=None) -> None:
        self.app = app
        self.fastapi_app = fastapi_app
        # key -> (monotonic_expires_at, headers_without_encoding, raw_body)
        self._status_cache: dict[tuple[str, bytes, str], tuple[float, list[tuple[bytes, bytes]], bytes]] = {}
        self._status_inflight: dict[tuple[str, bytes, str], asyncio.Event] = {}

    def _status_cache_key(self, scope, req_headers: list[tuple[bytes, bytes]]) -> tuple[str, bytes, str]:
        # Scope strictly by auth credentials + Host so signed-out and signed-in / loopback vs LAN
        # callers can never share cached status projections.
        h = hashlib.sha256()
        for hdr_name in (b"cookie", b"authorization", b"x-hermes-session-token", b"host", b"x-forwarded-host"):
            h.update(hdr_name)
            h.update(b":")
            h.update(_get_header(req_headers, hdr_name))
            h.update(b"\n")
        return (scope.get("path", ""), bytes(scope.get("query_string") or b""), h.hexdigest())

    def _invalidate_status_cache(self) -> None:
        self._status_cache.clear()

    async def _send_cached_status(
        self,
        send,
        headers: list[tuple[bytes, bytes]],
        body: bytes,
        *,
        method: str,
        wants_gzip: bool,
    ) -> None:
        out_headers = [kv for kv in headers if kv[0].lower() not in (b"content-length", b"content-encoding")]
        out_body = body
        if wants_gzip and method == "GET" and len(body) >= _GZIP_MIN_BYTES:
            comp = zlib.compressobj(level=_GZIP_LEVEL, method=zlib.DEFLATED, wbits=16 + zlib.MAX_WBITS)
            out_body = comp.compress(body) + comp.flush()
            out_headers.append((b"content-encoding", b"gzip"))
            out_headers = _append_vary_accept_encoding(out_headers)
        out_headers.append((b"content-length", str(len(out_body)).encode("ascii")))
        await send({"type": "http.response.start", "status": 200, "headers": out_headers})
        await send({"type": "http.response.body", "body": b"" if method == "HEAD" else out_body, "more_body": False})

    async def _handle_cached_status(self, scope, receive, send, req_headers: list[tuple[bytes, bytes]], *, method: str, wants_gzip: bool) -> None:
        key = self._status_cache_key(scope, req_headers)
        now = time.monotonic()
        cached = self._status_cache.get(key)
        if cached is not None and cached[0] > now:
            await self._send_cached_status(send, cached[1], cached[2], method=method, wants_gzip=wants_gzip)
            return

        # Single-flight coalescing: concurrent /api/status polls wait on one backend probe instead
        # of piling up worker threads and starving the Python GIL on RK3566.
        inflight = self._status_inflight.get(key)
        if inflight is not None:
            try:
                await asyncio.wait_for(inflight.wait(), timeout=15.0)
            except TimeoutError:
                pass
            cached = self._status_cache.get(key)
            if cached is not None and cached[0] > time.monotonic():
                await self._send_cached_status(send, cached[1], cached[2], method=method, wants_gzip=wants_gzip)
                return

        done = asyncio.Event()
        self._status_inflight[key] = done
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
            if captured_status == 200 and not _has_header(captured_headers, b"content-encoding"):
                if len(self._status_cache) >= _STATUS_CACHE_MAX_ENTRIES:
                    self._status_cache.clear()
                self._status_cache[key] = (time.monotonic() + _STATUS_CACHE_TTL_S, captured_headers, raw_body)
                await self._send_cached_status(send, captured_headers, raw_body, method=method, wants_gzip=wants_gzip)
            else:
                await send({"type": "http.response.start", "status": captured_status or 500, "headers": captured_headers})
                await send({"type": "http.response.body", "body": raw_body, "more_body": False})
        finally:
            if self._status_inflight.get(key) is done:
                self._status_inflight.pop(key, None)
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

    async def _serve_precompressed(self, scope, send, gz_path: Path, media_type: str, req_headers: list[tuple[bytes, bytes]]) -> None:
        st = gz_path.stat()
        etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}-gz"'.encode("ascii")
        inm = _get_header(req_headers, b"if-none-match")
        base_headers = [
            (b"content-type", media_type.encode("ascii")),
            (b"content-encoding", b"gzip"),
            (b"cache-control", _IMMUTABLE_CACHE),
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
        req_headers = list(scope.get("headers") or [])
        wants_gzip = _accepts_gzip(req_headers)

        # Mutating API/auth calls invalidate cached /api/status immediately so state changes reflect live.
        if method in _MUTATING_METHODS and (path.startswith("/api/") or path.startswith("/auth/")):
            self._invalidate_status_cache()

        # Single-flight TTL cache for /api/status (avoids 2.5-8s GIL-heavy polls starving WS handshake).
        if path == "/api/status" and method in ("GET", "HEAD") and _STATUS_CACHE_TTL_S > 0:
            await self._handle_cached_status(scope, receive, send, req_headers, method=method, wants_gzip=wants_gzip)
            return

        # Fast-path: zero-CPU precompressed hashed /assets/*.gz (skip CSS when proxy prefix rewrite applies).
        if (
            wants_gzip
            and method in ("GET", "HEAD")
            and path.startswith("/assets/")
            and not _has_header(req_headers, b"range")
            and not (path.endswith(".css") and bool(_get_header(req_headers, b"x-forwarded-prefix").strip()))
        ):
            web_dist = self._web_dist()
            if web_dist is not None:
                match = _resolve_precompressed_asset(web_dist, path)
                if match is not None:
                    gz_path, media_type = match
                    await self._serve_precompressed(scope, send, gz_path, media_type, req_headers)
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


def _patch_status_helpers() -> None:
    """Cache slow headless-invariant probes (like Chromium browser scanning) on ARM64 NAS."""
    try:
        from hermes_cli.web_routers import status as status_router
    except Exception:
        return
    orig_blocker = getattr(status_router, "real_profile_blocker", None)
    if not callable(orig_blocker) or getattr(orig_blocker, "_fnos_cached", False):
        return
    cache: dict[str, object] = {"ts": 0.0, "val": None, "set": False}
    lock = threading.Lock()

    def _cached_real_profile_blocker(*args, **kwargs):
        if args or kwargs:
            return orig_blocker(*args, **kwargs)
        now = time.monotonic()
        if cache["set"] and (now - float(cache["ts"])) < _BROWSER_PROBE_TTL_S:
            return cache["val"]
        with lock:
            now = time.monotonic()
            if cache["set"] and (now - float(cache["ts"])) < _BROWSER_PROBE_TTL_S:
                return cache["val"]
            val = orig_blocker()
            cache["val"] = val
            cache["ts"] = time.monotonic()
            cache["set"] = True
            return val

    _cached_real_profile_blocker._fnos_cached = True
    status_router.real_profile_blocker = _cached_real_profile_blocker


def _prewarm_ws_module_background() -> None:
    """Pre-import tui_gateway.ws in a daemon thread so the first browser /api/ws connect doesn't stall."""
    def _load() -> None:
        try:
            time.sleep(1.0)
            if "tui_gateway.ws" not in sys.modules:
                importlib.import_module("tui_gateway.ws")
        except Exception:
            pass

    threading.Thread(target=_load, name="hermes-fnos-ws-prewarm", daemon=True).start()


def attach_perf_middleware(fastapi_app) -> bool:
    """Idempotently attach FnOSWebPerfMiddleware to a FastAPI app."""
    if getattr(fastapi_app.state, "_fnos_web_perf_attached", False):
        return False
    fastapi_app.add_middleware(FnOSWebPerfMiddleware, fastapi_app=fastapi_app)
    fastapi_app.state._fnos_web_perf_attached = True
    _patch_status_helpers()
    _prewarm_ws_module_background()
    return True


class _LazyWebServerLoader(importlib.abc.Loader):
    def __init__(self, wrapped_loader) -> None:
        self._wrapped = wrapped_loader

    def create_module(self, spec):
        if hasattr(self._wrapped, "create_module"):
            return self._wrapped.create_module(spec)
        return None

    def exec_module(self, module) -> None:
        self._wrapped.exec_module(module)
        app = getattr(module, "app", None)
        if app is not None:
            try:
                attach_perf_middleware(app)
            except Exception:
                pass


class _LazyWebServerFinder(importlib.abc.MetaPathFinder):
    TARGET = "hermes_cli.web_server"

    def find_spec(self, fullname, path, target=None):
        if fullname != self.TARGET:
            return None
        try:
            sys.meta_path.remove(self)
        except ValueError:
            pass
        spec = None
        for finder in list(sys.meta_path):
            find_spec = getattr(finder, "find_spec", None)
            if find_spec is None:
                continue
            spec = find_spec(fullname, path, target)
            if spec is not None:
                break
        if spec is None or spec.loader is None:
            return spec
        spec.loader = _LazyWebServerLoader(spec.loader)
        return spec


def install_gateway_perf() -> None:
    """Called by the packaged virtualenv .pth hook. Zero eager import overhead."""
    if "gateway" not in sys.argv or os.environ.get("HERMES_FNOS_WEB_PERF", "1") == "0":
        return
    existing = sys.modules.get(_LazyWebServerFinder.TARGET)
    if existing is not None:
        app = getattr(existing, "app", None)
        if app is not None:
            try:
                attach_perf_middleware(app)
            except Exception:
                pass
        return
    if not any(isinstance(f, _LazyWebServerFinder) for f in sys.meta_path):
        sys.meta_path.insert(0, _LazyWebServerFinder())
