"""ASGI response encoding, precompressed assets and their bounded memory cache."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import gzip
from pathlib import Path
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


def get_header(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
    target = name.lower()
    for k, v in headers:
        if k.lower() == target:
            return v
    return b""


def has_header(headers: list[tuple[bytes, bytes]], name: bytes) -> bool:
    target = name.lower()
    return any(k.lower() == target for k, _ in headers)


def accepts_gzip(headers: list[tuple[bytes, bytes]]) -> bool:
    ae = get_header(headers, b"accept-encoding").decode("latin-1", errors="ignore").lower()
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


def encode_cached_body(headers: list[tuple[bytes, bytes]], body: bytes) -> tuple[bytes, bool]:
    if len(body) >= _GZIP_MIN_BYTES and _is_compressible_type(get_header(headers, b"content-type")):
        return _gzip_bytes(body), True
    return body, False


async def send_cached_response(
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


def resolve_precompressed_asset(web_dist: Path, path: str, native_asset=None):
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
    if native_asset is not None:
        try:
            asset = native_asset.resolve(web_dist, path[1:])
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


class HotAssetCache:
    """Bounded in-memory LRU cache for precompressed static .gz assets.

    Validates (mtime_ns, size) against stat on lookup so upgrades/hermes update
    never serve stale bytes while avoiding disk reads and threadpool hops on hits.
    """

    def __init__(self, max_bytes: int, single_max_bytes: int, *, clock=time.monotonic) -> None:
        self._clock = clock
        self._max_bytes = max_bytes
        self._single_max_bytes = single_max_bytes
        self._total_bytes = 0
        # path_str -> (mtime_ns, size, data)
        self._entries: OrderedDict[str, tuple[int, int, bytes]] = OrderedDict()
        self._last_used = 0.0

    def prune_idle(self) -> None:
        if self._entries and self._clock() - self._last_used >= 300:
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
        self._last_used = self._clock()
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
        self._last_used = self._clock()

    def __bool__(self) -> bool:
        return bool(self._entries)


async def serve_precompressed(
    scope, send, match, req_headers: list[tuple[bytes, bytes]], *,
    cache: HotAssetCache, single_max_bytes: int, schedule_sweep,
) -> None:
    source, media_type, cache_control = match
    native = not isinstance(source, Path)
    if native:
        # The Rust resolver pins the opened inode across an app update.
        size, mtime, key = source.size, source.mtime_ns, source.identity
    else:
        st = source.stat()
        size, mtime, key = st.st_size, st.st_mtime_ns, source
    etag = f'"{mtime:x}-{size:x}-gz"'.encode("ascii")
    inm = get_header(req_headers, b"if-none-match")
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
    cached = cache.get(key, mtime, size)
    if cached is not None:
        await send({"type": "http.response.body", "body": cached, "more_body": False})
        return

    # Fast-path 2: single-shot read + populate memory LRU for assets <= single cap.
    if size <= single_max_bytes:
        if native:
            data = await asyncio.to_thread(source.read, size)
        else:
            data = await asyncio.to_thread(source.read_bytes)
        cache.put(key, mtime, size, data)
        schedule_sweep()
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


def wrap_send(send, *, method: str, path: str, wants_gzip: bool):
    """Apply static cache policy and stream compression without buffering SSE."""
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
                and not has_header(headers, b"cache-control")
            ):
                headers.append((b"cache-control", _STATIC_CACHE))

            content_type = get_header(headers, b"content-type")
            content_length_raw = get_header(headers, b"content-length")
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
                and not has_header(headers, b"content-encoding")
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

    return send_wrapper
