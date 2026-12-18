"""Hermes Agent fnOS low-RAM runtime hook (loaded via PYTHONPATH).

Activated ONLY when HERMES_FNOS_LOWMEM=1 and running the long-lived `gateway`
process. Periodically runs gc.collect() + glibc malloc_trim(0) so startup peak
allocations (e.g. parsing 7 MB models_dev_cache.json and 690+ FastAPI routes)
are returned to the Linux kernel instead of staying pinned in RSS on 4 GB NAS
hardware. Never modifies upstream files and survives `hermes update`.
"""

from __future__ import annotations

import os
import sys


def _should_enable() -> bool:
    if os.environ.get("HERMES_FNOS_LOWMEM") != "1":
        return False
    argv = [a.lower() for a in sys.argv]
    return "gateway" in argv


def _start_trim_thread() -> None:
    import ctypes
    import gc
    import threading
    import time

    try:
        libc = ctypes.CDLL("libc.so.6")
        malloc_trim = libc.malloc_trim
        malloc_trim.argtypes = [ctypes.c_size_t]
        malloc_trim.restype = ctypes.c_int
    except Exception:
        malloc_trim = None

    initial_delay = max(10, int(os.environ.get("HERMES_FNOS_TRIM_INIT_SEC", "25") or "25"))
    interval = max(60, int(os.environ.get("HERMES_FNOS_TRIM_INTERVAL_SEC", "300") or "300"))

    def _loop() -> None:
        time.sleep(initial_delay)
        while True:
            try:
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
