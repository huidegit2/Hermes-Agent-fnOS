"""Prepare and publish the launch environment shared by both watchdogs."""
from __future__ import annotations

import os
from pathlib import Path
import shlex


def tune_memory(env: dict[str, str], lowmem_path: Path) -> None:
    # Low-RAM NAS optimizations (essential on 4 GB ARM64 RK3566 devices):
    # - MALLOC_ARENA_MAX=2 prevents glibc multi-threaded arena RSS bloat (~100-180 MB savings)
    # - MALLOC_MMAP/TRIM_THRESHOLD=64KB returns freed large buffers (e.g. 7 MB models_dev_cache) to OS
    # - HERMES_FNOS_LOWMEM=1 + PYTHONPATH lowmem/sitecustomize.py runs periodic gc + malloc_trim(0)
    # - Cap uv concurrency & Node heap so updates never exhaust RAM/Swap
    env.setdefault("MALLOC_ARENA_MAX", "2")
    env.setdefault("MALLOC_MMAP_THRESHOLD_", "65536")
    env.setdefault("MALLOC_TRIM_THRESHOLD_", "65536")
    env.setdefault("HERMES_FNOS_LOWMEM", "1")
    env.setdefault("UV_CONCURRENT_DOWNLOADS", "2")
    env.setdefault("UV_CONCURRENT_INSTALLS", "2")
    env.setdefault("NODE_OPTIONS", "--max-old-space-size=512")
    if lowmem_path.is_dir():
        existing_pp = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pp.split(":") if p]
        if str(lowmem_path) not in parts:
            env["PYTHONPATH"] = f"{lowmem_path}:{existing_pp}" if existing_pp else str(lowmem_path)


def configure_network(env: dict[str, str], settings: dict[str, str], pypi_index: str) -> None:
    proxy = settings.get("HERMES_PROXY", "").strip()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        if proxy:
            env[key] = proxy
        else:
            env.pop(key, None)
    # Remove inherited index values so clearing a mirror or switching to direct mode works after watchdog exec.
    for key in ("UV_INDEX_URL", "PIP_INDEX_URL"):
        env.pop(key, None)
    if pypi_index:
        env["UV_INDEX_URL"] = pypi_index
        env["PIP_INDEX_URL"] = pypi_index
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"


def publish(env: dict[str, str], settings: dict[str, str], binary: Path, target: Path) -> None:
    """Persist resolved subprocess environment for the native and Bash watchdogs."""
    export_keys = (
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "TMPDIR",
        "HERMES_APP_DIR",
        "HERMES_HOME",
        "HERMES_RUNTIME_DIR",
        "HERMES_WEBAPP_DIST",
        "HERMES_FNOS_LOWMEM",
        "HERMES_FNOS_WEB_PERF",
        "HERMES_FNOS_WS_DEFLATE",
        "HERMES_FNOS_KEEPALIVE_S",
        "HERMES_FNOS_BROWSER_SCAN",
        "HERMES_FNOS_UVLOOP",
        "HERMES_FNOS_STATUS_CACHE_TTL",
        "HERMES_FNOS_BOOT_CACHE_TTL",
        "HERMES_FNOS_MODEL_CACHE_TTL",
        "HERMES_FNOS_MODEL_PROBE_BUDGET_S",
        "HERMES_FNOS_MODELS_DEV_IDLE_SEC",
        "HERMES_FNOS_KEEP_OPENAPI",
        "HERMES_FNOS_STATIC_MEM_MB",
        "UV_INDEX_URL",
        "PIP_INDEX_URL",
        "UV_NO_CONFIG",
        "PIP_CONFIG_FILE",
        "UV_CACHE_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_CONCURRENT_DOWNLOADS",
        "UV_CONCURRENT_INSTALLS",
        "PYTHONUTF8",
        "PYTHONUNBUFFERED",
        "PYTHONPATH",
        "CI",
        "MALLOC_ARENA_MAX",
        "MALLOC_MMAP_THRESHOLD_",
        "MALLOC_TRIM_THRESHOLD_",
        "NODE_OPTIONS",
        "LD_LIBRARY_PATH",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "NO_PROXY",
        "no_proxy",
    )
    unset_keys = ("HERMES_WEBAPP_DIST", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "UV_INDEX_URL", "PIP_INDEX_URL", "UV_NO_CONFIG", "PIP_CONFIG_FILE")
    lines = [
        f"export HERMES_PORT={shlex.quote(settings['HERMES_PORT'])}",
        f"export HERMES_BIN={shlex.quote(str(binary))}",
    ]
    for k in export_keys:
        if k in env and env[k] != "":
            lines.append(f"export {k}={shlex.quote(env[k])}")
        elif k in unset_keys:
            lines.append(f"unset {k}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(target)
