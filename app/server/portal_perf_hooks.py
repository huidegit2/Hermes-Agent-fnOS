"""Gateway runtime tuning and guarded patches for upstream HTTP handlers."""

from __future__ import annotations

import ctypes
import gc
import importlib
import os
import sys
import threading
import time
import warnings

_BROWSER_PROBE_TTL_S = 300.0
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


def schedule_post_heavy_trim(delay_s: float = 2.0, min_interval_s: float = 15.0) -> None:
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


def patch_status_helpers() -> None:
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


def trim_fastapi_openapi(fastapi_app) -> None:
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


def patch_uvicorn_builder(module, fn_name: str) -> bool:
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


def prewarm_modules_background() -> None:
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


def install_uvloop_if_available() -> bool:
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


def patch_config_read_scope(module) -> None:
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


def patch_discovery_scope(module) -> None:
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
