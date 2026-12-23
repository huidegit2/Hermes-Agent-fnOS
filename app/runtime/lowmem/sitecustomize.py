"""Hermes Agent fnOS low-RAM runtime hook (loaded via PYTHONPATH / venv .pth).

Activated ONLY when HERMES_FNOS_LOWMEM=1 and running the long-lived `gateway`
process. Tightens GC thresholds, evicts the ~50-70 MiB in-memory models.dev dict
after idle periods (leaving the disk cache intact so reloads are instant), and
periodically runs gc.collect() + glibc malloc_trim(0) so peak allocations return
to the Linux kernel instead of staying pinned in RSS/Swap on 4 GB NAS hardware.
Never modifies upstream files and survives `hermes update`.
"""

from __future__ import annotations

import os
import sys
import time


def _should_enable() -> bool:
    if os.environ.get("HERMES_FNOS_LOWMEM") != "1":
        return False
    argv = [a.lower() for a in sys.argv]
    return "gateway" in argv


def _ensure_models_dev_access_hook() -> object | None:
    """Instrument agent.models_dev.fetch_models_dev lazily once the module is imported."""
    mod = sys.modules.get("agent.models_dev")
    if mod is None:
        return None
    orig_fetch = getattr(mod, "fetch_models_dev", None)
    if callable(orig_fetch) and not getattr(orig_fetch, "_fnos_lowmem_tracked", False):
        import inspect
        import threading

        # If an upstream update changes the disk-only API, keep the resident
        # registry rather than interfering with normal fetches.
        try:
            inspect.signature(orig_fetch).bind(allow_network=False)
        except (ValueError, TypeError):
            return None
        reload_lock = threading.Lock()
        mod._fnos_last_access = time.monotonic()

        def _tracked_fetch(*args, _orig=orig_fetch, _mod=mod, **kwargs):
            _mod._fnos_last_access = time.monotonic()
            force = args[0] if args else kwargs.get("force_refresh", False)
            if not force and not _mod._models_dev_cache:
                # Only coalesce disk hydration. Never hold our lock across a network
                # request or take upstream's non-reentrant foreground fetch lock.
                with reload_lock:
                    if not _mod._models_dev_cache:
                        disk_data = _orig(allow_network=False)
                        if not kwargs.get("allow_network", True):
                            return disk_data
            return _orig(*args, **kwargs)

        _tracked_fetch._fnos_lowmem_tracked = True
        mod.fetch_models_dev = _tracked_fetch
    return mod


def _verified_registry_file(mod, cache):
    """Match upstream's compact UTF-8 JSON one provider at a time, without a second registry.

    A successful download doesn't imply that its atomic disk write succeeded. A stale,
    corrupt or differently formatted file is not proof of a recoverable copy.
    """
    import json

    try:
        path = mod._get_cache_path()
        verify_snapshot = getattr(cache, "_fnos_verified_file", None)
        if verify_snapshot is not None:
            return verify_snapshot(path)
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if stream.read(1) != b"{":
                return None
            for index, (name, provider) in enumerate(cache.items()):
                if index and stream.read(1) != b",":
                    return None
                pair = json.dumps({name: provider}, ensure_ascii=False, separators=(",", ":"))[1:-1].encode()
                if stream.read(len(pair)) != pair:
                    return None
            if stream.read(2) != b"}":
                return None
        return path, before
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


def evict_idle_models_dev_cache(idle_sec: float) -> bool:
    """Drop agent.models_dev._models_dev_cache after idle_sec of inactivity.

    Keeps ~/.hermes/models_dev_cache.json untouched on disk and never blocks
    a live foreground fetch or background refresh.
    """
    if idle_sec <= 0:
        return False
    mod = _ensure_models_dev_access_hook()
    if mod is None:
        return False
    cache = getattr(mod, "_models_dev_cache", None)
    if not cache:
        return False
    if getattr(mod, "_models_dev_refresh_in_flight", False):
        return False
    last_access = getattr(mod, "_fnos_last_access", None)
    if last_access is None:
        mod._fnos_last_access = time.monotonic()
        return False
    if (time.monotonic() - float(last_access)) < idle_sec:
        return False
    fetch_lock = getattr(mod, "_models_dev_fetch_lock", None)
    if fetch_lock is None or fetch_lock.locked():
        return False
    verified = _verified_registry_file(mod, cache)
    if verified is None or not fetch_lock.acquire(blocking=False):
        return False
    try:
        # Re-check after taking the lock in case a concurrent caller just accessed it.
        cur_last = getattr(mod, "_fnos_last_access", None)
        if cur_last is None or (time.monotonic() - float(cur_last)) < idle_sec:
            return False
        if getattr(mod, "_models_dev_refresh_in_flight", False):
            return False
        if mod._models_dev_cache is not cache:
            return False
        path, before = verified
        try:
            after = path.stat()
        except OSError:
            return False
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns):
            return False
        mod._models_dev_cache = {}
        mod._models_dev_cache_time = 0
        return True
    finally:
        fetch_lock.release()


def _start_trim_thread() -> None:
    import ctypes
    import gc
    import threading

    try:
        gc.set_threshold(500, 8, 8)
    except Exception:
        pass

    try:
        libc = ctypes.CDLL("libc.so.6")
        malloc_trim = libc.malloc_trim
        malloc_trim.argtypes = [ctypes.c_size_t]
        malloc_trim.restype = ctypes.c_int
    except Exception:
        malloc_trim = None

    initial_delay = max(10, int(os.environ.get("HERMES_FNOS_TRIM_INIT_SEC", "25") or "25"))
    interval = max(60, int(os.environ.get("HERMES_FNOS_TRIM_INTERVAL_SEC", "180") or "180"))
    models_dev_idle = float(os.environ.get("HERMES_FNOS_MODELS_DEV_IDLE_SEC", "300") or "300")

    def _loop() -> None:
        time.sleep(initial_delay)
        while True:
            try:
                evict_idle_models_dev_cache(models_dev_idle)
                gc.collect()
                if malloc_trim is not None:
                    malloc_trim(0)
            except Exception:
                pass
            time.sleep(interval)

    t = threading.Thread(target=_loop, name="hermes-fnos-lowmem", daemon=True)
    t.start()


if _should_enable():
    try:
        _start_trim_thread()
    except Exception:
        pass
