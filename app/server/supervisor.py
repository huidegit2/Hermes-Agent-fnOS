#!/usr/bin/env python3
"""Hermes Agent native fnOS supervisor & first-boot/update portal.

Runs exclusively on the host's built-in Python 3 standard library.
- Normal boot: syncs wizard settings (port/auth/proxy/workspace) and runs
  `hermes gateway run --replace` serving the official Hermes Desktop Webapp.
- First boot (Full .tar.xz/.tar.gz seed or Slim online bootstrap + bundled
  static dist-webapp) or triggered `hermes update`: serves an official
  Hermes-styled (@nous-research/ui) live-progress portal on the app port until
  Hermes is ready, then hands off the port cleanly to `hermes gateway run`.
"""

from __future__ import annotations

import collections
import hashlib
from http.cookies import SimpleCookie
import http.server
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.parse

APP_DIR = Path(os.environ.get("HERMES_APP_DIR") or Path(__file__).resolve().parent.parent)
SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
import portal_auth
VAR_DIR = Path(os.environ.get("TRIM_PKGVAR") or "/tmp/hermes-agent-fnos")
HOME_DIR = VAR_DIR / "userhome"
HERMES_HOME = VAR_DIR / "home"
INSTALL_DIR = VAR_DIR / "hermes-agent"
RUNTIME_DIR = HERMES_HOME / "tools"
CACHE_DIR = VAR_DIR / "cache"
TMP_DIR = VAR_DIR / "tmp"
CONFIG_ENV = VAR_DIR / "fnos.env"
PENDING_PASS_FILE = VAR_DIR / ".pending_password"
TRIGGER_UPDATE_FILE = VAR_DIR / ".trigger_update"
DEFAULTS_APPLIED_FILE = VAR_DIR / ".fnos_defaults_applied"
PORTAL_ACTIVE_FILE = VAR_DIR / ".portal_active"
RUNTIME_ENV_FILE = VAR_DIR / ".gateway-runtime.env"
SEED_ARCHIVE_XZ = APP_DIR / "seed" / "hermes-seed.tar.xz"
SEED_ARCHIVE_GZ = APP_DIR / "seed" / "hermes-seed.tar.gz"
WEBAPP_DIST_ARCHIVE = APP_DIR / "seed" / "webapp-dist.tar.gz"
PACKAGED_WEBAPP_DIR = VAR_DIR / "packaged-webapp" / "dist-webapp"
PACKAGED_WEBAPP_STAMP = VAR_DIR / "packaged-webapp" / ".archive-stamp"
INSTALL_SCRIPT = APP_DIR / "scripts" / "install.sh"
WATCHDOG_SCRIPT = APP_DIR / "scripts" / "watchdog.sh"
LOWMEM_PYTHONPATH = APP_DIR / "runtime" / "lowmem"
UV_PIN_VERSION = "0.13.5"
LOWMEM_DEFAULT_DISABLED_PLUGINS = [
    "google",
    "hermes-mobile-app-connector",
    "qqbot",
    "weixin",
]

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")

_SHUTDOWN = threading.Event()
_CHILD_LOCK = threading.Lock()
_CHILD_PROC: subprocess.Popen | None = None


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def log_line(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def find_full_seed_archive() -> Path | None:
    for cand in (SEED_ARCHIVE_XZ, SEED_ARCHIVE_GZ):
        if cand.is_file():
            return cand
    return None


def parse_env_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        data[key] = val
    return data


def save_env_file(path: Path, data: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{k}={shlex.quote(str(v))}" for k, v in sorted(data.items())]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def current_settings() -> dict[str, str]:
    env_data = parse_env_file(CONFIG_ENV)
    port = env_data.get("HERMES_PORT") or os.environ.get("HERMES_PORT") or "9120"
    try:
        port_num = int(port)
        if not (1024 <= port_num <= 65535):
            port_num = 9120
    except ValueError:
        port_num = 9120
    return {
        "HERMES_PORT": str(port_num),
        "HERMES_USERNAME": env_data.get("HERMES_USERNAME") or "admin",
        "HERMES_PROXY": env_data.get("HERMES_PROXY") or "",
        "HERMES_CHANNEL": env_data.get("HERMES_CHANNEL") if env_data.get("HERMES_CHANNEL") in ("stable", "main") else "stable",
        "HERMES_MIRROR": env_data.get("HERMES_MIRROR") or "direct",
        "HERMES_PYPI_INDEX": env_data.get("HERMES_PYPI_INDEX") or "",
    }


def detect_target() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "linux-x64"
    if machine in ("aarch64", "arm64"):
        return "linux-arm64"
    return f"linux-{machine}"


def build_subprocess_env(settings: dict[str, str]) -> dict[str, str]:
    for d in (VAR_DIR, HOME_DIR, HOME_DIR / ".local" / "bin", HERMES_HOME, RUNTIME_DIR, CACHE_DIR, TMP_DIR):
        d.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    base_path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    extra_bins = [
        str(INSTALL_DIR / ".hermes" / "bin"),
        str(HOME_DIR / ".local" / "bin"),
        str(APP_DIR / "runtime" / "bin"),
    ]
    env["PATH"] = ":".join(extra_bins) + ":" + env.get("PATH", base_path)
    env["HOME"] = str(HOME_DIR)
    env["XDG_CONFIG_HOME"] = str(HOME_DIR / ".config")
    env["XDG_DATA_HOME"] = str(HOME_DIR / ".local" / "share")
    env["XDG_CACHE_HOME"] = str(CACHE_DIR)
    env["TMPDIR"] = str(TMP_DIR)
    env["HERMES_HOME"] = str(HERMES_HOME)
    env["HERMES_RUNTIME_DIR"] = str(RUNTIME_DIR)
    env["UV_CACHE_DIR"] = str(CACHE_DIR / "uv")
    env["UV_PYTHON_INSTALL_DIR"] = str(RUNTIME_DIR / "uv-python")
    # A system-wide uv config or site config must not override the selected per-app index.
    env["UV_NO_CONFIG"] = "1"
    env["PIP_CONFIG_FILE"] = "/dev/null"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env["CI"] = "1"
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
    if LOWMEM_PYTHONPATH.is_dir():
        existing_pp = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pp.split(":") if p]
        if str(LOWMEM_PYTHONPATH) not in parts:
            env["PYTHONPATH"] = f"{LOWMEM_PYTHONPATH}:{existing_pp}" if existing_pp else str(LOWMEM_PYTHONPATH)

    # Point Hermes at our prebuilt static Webapp renderer so neither initial boot nor
    # `hermes update` ever launches a 2 GB Vite/Babel build on low-RAM NAS hardware.
    active_webapp_dist = resolve_active_webapp_dist()
    if active_webapp_dist is not None:
        env["HERMES_WEBAPP_DIST"] = str(active_webapp_dist)

    lib_dir = APP_DIR / "runtime" / "lib"
    if lib_dir.is_dir():
        existing_ld = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{existing_ld}" if existing_ld else str(lib_dir)

    proxy = settings.get("HERMES_PROXY", "").strip()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        if proxy:
            env[key] = proxy
        else:
            env.pop(key, None)
    # Remove inherited index values so clearing a mirror or switching to direct mode works after watchdog exec.
    for key in ("UV_INDEX_URL", "PIP_INDEX_URL"):
        env.pop(key, None)
    pypi_index = settings.get("HERMES_PYPI_INDEX", "").strip()
    if pypi_index:
        env["UV_INDEX_URL"] = pypi_index
        env["PIP_INDEX_URL"] = pypi_index
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    env["no_proxy"] = "127.0.0.1,localhost,::1"
    return env


def hermes_bin() -> Path:
    return INSTALL_DIR / ".hermes" / "bin" / "hermes"


def resolve_active_webapp_dist() -> Path | None:
    for cand in (PACKAGED_WEBAPP_DIR, INSTALL_DIR / "apps" / "desktop" / "dist-webapp"):
        if (cand / "index.html").is_file():
            return cand
    return None


def webapp_dist_ready() -> bool:
    return resolve_active_webapp_dist() is not None


_I18N_GUARD_MARKER = 'id="hermes-fnos-i18n-guard"'
_I18N_GUARD_SCRIPT = """<script id="hermes-fnos-i18n-guard">(function(){try{var K="hermes.fnos.display.language";function defLang(){var n=(navigator.language||"").toLowerCase();if(n.indexOf("zh-tw")===0||n.indexOf("zh-hk")===0||n.indexOf("zh-mo")===0||n.indexOf("zh-hant")===0)return"zh-hant";if(n.indexOf("zh")===0)return"zh";return"zh"}function readLocal(){try{var v=localStorage.getItem(K);return v&&v.trim()?v.trim():""}catch(e){return""}}function writeLocal(v){try{if(typeof v==="string"&&v.trim())localStorage.setItem(K,v.trim())}catch(e){}}var origFetch=window.fetch;if(typeof origFetch!=="function")return;window.fetch=function(input,init){var url="";try{url=typeof input==="string"?input:(input&&typeof input.url==="string"?input.url:String(input||""))}catch(e){}var method=((init&&init.method)||(input&&input.method)||"GET").toUpperCase();var isCfg=url.indexOf("/api/config")!==-1&&(url.indexOf("/api/config/")===-1);if(isCfg&&method==="PUT"&&init&&typeof init.body==="string"){try{var body=JSON.parse(init.body);var lang=body&&body.config&&body.config.display&&body.config.display.language;if(typeof lang==="string"&&lang.trim())writeLocal(lang)}catch(e){}}var p=origFetch.apply(this,arguments);if(isCfg&&method==="GET"&&url.indexOf("include_defaults=false")!==-1){return p.then(function(resp){if(!resp||!resp.ok)return resp;return resp.clone().json().then(function(data){if(!data||typeof data!=="object")return resp;var cur=data.display&&typeof data.display==="object"?data.display.language:"";if(typeof cur==="string"&&cur.trim()){writeLocal(cur);return resp}var chosen=readLocal()||defLang();var nextDisplay=Object.assign({},data.display&&typeof data.display==="object"?data.display:{},{language:chosen});var nextData=Object.assign({},data,{display:nextDisplay});var hdrs=new Headers(resp.headers);hdrs.delete("content-length");hdrs.set("content-type","application/json; charset=utf-8");return new Response(JSON.stringify(nextData),{status:resp.status,statusText:resp.statusText,headers:hdrs})}).catch(function(){return resp})})}return p}}catch(e){}})();</script>"""


def patch_webapp_notranslate(dist_dir: Path) -> bool:
    """Patch Webapp index.html for fnOS:
    1) Prevent browser auto-translate extensions from mutating React 19 text nodes (insertBefore crash).
    2) Inject lightweight i18n guard so Webapp defaults to Simplified Chinese and persists language
       switches across browser refreshes even when behind reverse proxies or cold-start races.
    """
    index_html = dist_dir / "index.html"
    if not index_html.is_file():
        return False
    text = index_html.read_text(encoding="utf-8", errors="replace")
    changed = False
    if 'name="google" content="notranslate"' not in text:
        text = re.sub(
            r"(<head[^>]*>)",
            r'\1\n<meta name="google" content="notranslate">',
            text,
            count=1,
            flags=re.IGNORECASE,
        )
        changed = True
    if _I18N_GUARD_MARKER not in text:
        text = re.sub(
            r"(<head[^>]*>)",
            lambda m: m.group(1) + "\n" + _I18N_GUARD_SCRIPT,
            text,
            count=1,
            flags=re.IGNORECASE,
        )
        changed = True
    if 'translate="no"' not in text:
        text = re.sub(
            r"<html\b([^>]*)>",
            lambda m: f'<html{m.group(1)} translate="no" class="notranslate">' if "class=" not in m.group(1) else f'<html{m.group(1)} translate="no">',
            text,
            count=1,
            flags=re.IGNORECASE,
        )
        changed = True
    if changed:
        index_html.write_text(text, encoding="utf-8")
    return changed


def is_hermes_cli_installed(env: dict[str, str] | None = None) -> bool:
    hb = hermes_bin()
    if not (hb.is_file() and os.access(hb, os.X_OK)):
        return False
    # Actually probe the launcher: an interrupted update or stale @appdata can leave
    # an executable wrapper whose underlying Python interpreter is gone (exit 127).
    try:
        probe_env = env if env is not None else build_subprocess_env(current_settings())
        res = subprocess.run(
            [str(hb), "--version"],
            cwd=str(INSTALL_DIR) if INSTALL_DIR.is_dir() else None,
            env=probe_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def is_hermes_installed(env: dict[str, str] | None = None) -> bool:
    return is_hermes_cli_installed(env) and webapp_dist_ready()


def stage_bundled_uv(emit) -> None:
    bundled_uv = APP_DIR / "runtime" / "bin" / "uv"
    if not bundled_uv.is_file():
        return
    target = detect_target()
    slot = RUNTIME_DIR / f"uv-{UV_PIN_VERSION}-{target}"
    dest = slot / "uv"
    if dest.is_file() and os.access(dest, os.X_OK):
        return
    slot.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bundled_uv, dest)
    os.chmod(dest, 0o755)
    bundled_uvx = APP_DIR / "runtime" / "bin" / "uvx"
    if bundled_uvx.is_file():
        shutil.copy2(bundled_uvx, slot / "uvx")
        os.chmod(slot / "uvx", 0o755)
    emit(f"已就绪内置 uv {UV_PIN_VERSION} ({target})")


def preseed_declined_packages(emit) -> None:
    """Pre-decline heavy headless-unneeded optional defaults (chromium/cua-driver) before first pm install."""
    install_id = hashlib.sha256(str(INSTALL_DIR.resolve()).encode("utf-8")).hexdigest()[:16]
    declined_file = HERMES_HOME / "installs" / install_id / "declined-packages.json"
    if declined_file.is_file():
        return
    declined_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": 1, "declined": ["chromium", "cua-driver"]}
    declined_file.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(declined_file, 0o600)
    emit("已预设无头 NAS 精简策略（跳过 Chromium 浏览器与桌面控制驱动）")


def install_bundled_webapp_dist(emit, *, force: bool = False) -> bool:
    """Unpack prebuilt platform-independent static dist-webapp into VAR_DIR/packaged-webapp
    (served via HERMES_WEBAPP_DIST so neither boot nor `hermes update` runs 2 GB Vite on NAS)."""
    if not WEBAPP_DIST_ARCHIVE.is_file():
        existing = INSTALL_DIR / "apps" / "desktop" / "dist-webapp"
        if (existing / "index.html").is_file():
            patch_webapp_notranslate(existing)
            return True
        return False
    st = WEBAPP_DIST_ARCHIVE.stat()
    archive_sig = f"{st.st_size}:{int(st.st_mtime)}"
    if (
        not force
        and (PACKAGED_WEBAPP_DIR / "index.html").is_file()
        and PACKAGED_WEBAPP_STAMP.is_file()
        and PACKAGED_WEBAPP_STAMP.read_text(encoding="utf-8", errors="replace").strip() == archive_sig
    ):
        patch_webapp_notranslate(PACKAGED_WEBAPP_DIR)
        return True
    dest_parent = PACKAGED_WEBAPP_DIR.parent
    dest_parent.mkdir(parents=True, exist_ok=True)
    if PACKAGED_WEBAPP_DIR.exists():
        shutil.rmtree(PACKAGED_WEBAPP_DIR, ignore_errors=True)
    emit("正在装配内置跨平台预编译 Webapp 静态前端（启用 HERMES_WEBAPP_DIST 免现场编译）...")
    with tarfile.open(WEBAPP_DIST_ARCHIVE, "r:gz") as tf:
        tf.extractall(path=dest_parent)
    if (PACKAGED_WEBAPP_DIR / "index.html").is_file():
        patch_webapp_notranslate(PACKAGED_WEBAPP_DIR)
        PACKAGED_WEBAPP_STAMP.write_text(archive_sig + "\n", encoding="utf-8")
        emit("预编译 Webapp 前端装配完成（已注入防浏览器自动翻译保护）！")
        return True
    return False


def ensure_workspace_link(emit) -> None:
    share_paths = os.environ.get("TRIM_DATA_SHARE_PATHS", "")
    first_share = share_paths.split(":", 1)[0].strip() if share_paths else ""
    if not first_share:
        return
    share_dir = Path(first_share)
    try:
        share_dir.mkdir(parents=True, exist_ok=True)
        link = HERMES_HOME / "workspace"
        if link.is_symlink():
            if os.readlink(link) != str(share_dir):
                link.unlink()
                link.symlink_to(share_dir)
        elif not link.exists():
            link.symlink_to(share_dir)
        emit(f"已挂载飞牛共享工作区: {share_dir}")
    except OSError as exc:
        emit(f"提示：共享工作区挂载跳过 ({exc})")


def run_logged_cmd(
    cmd: list[str],
    env: dict[str, str],
    emit,
    cwd: Path | None = None,
    input_text: str | None = None,
    on_line=None,
) -> int:
    # Avoid writing password-stdin values or credential-bearing argv into the bootstrap log.
    printable = "<redacted command>" if input_text is not None else " ".join(shlex.quote(c) for c in cmd)
    emit(f"$ {printable}")
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=True,
    )
    with _CHILD_LOCK:
        global _CHILD_PROC
        _CHILD_PROC = proc
    try:
        if input_text is not None and proc.stdin is not None:
            proc.stdin.write(input_text)
            proc.stdin.close()
        assert proc.stdout is not None
        for line in proc.stdout:
            clean = strip_ansi(line).rstrip("\r\n")
            if clean:
                emit(clean)
                if on_line is not None:
                    on_line(clean)
        proc.wait()
        return proc.returncode
    finally:
        with _CHILD_LOCK:
            if _CHILD_PROC is proc:
                _CHILD_PROC = None


def patch_webapp_config(env: dict[str, str], settings: dict[str, str], emit) -> None:
    """Configure webapp.enabled/host/port and first-boot fnOS defaults (Simplified Chinese + low-RAM) safely.

    Never overwrites user's explicit display.language, plugins.disabled, or curator.enabled choices.
    """
    port = int(settings["HERMES_PORT"])
    apply_first_boot_defaults = not DEFAULTS_APPLIED_FILE.is_file()
    disabled_list_repr = repr(LOWMEM_DEFAULT_DISABLED_PLUGINS)
    py_script = (
        "from hermes_cli.config import load_config, read_raw_config, save_config\n"
        "raw = read_raw_config()\n"
        "if not isinstance(raw, dict):\n"
        "    raw = {}\n"
        "cfg = load_config()\n"
        "webapp = cfg.get('webapp')\n"
        "if not isinstance(webapp, dict):\n"
        "    webapp = {}\n"
        "webapp['enabled'] = True\n"
        "webapp['host'] = '0.0.0.0'\n"
        f"webapp['port'] = {port}\n"
        "cfg['webapp'] = webapp\n"
        "preserve = set()\n"
        "raw_display = raw.get('display') if isinstance(raw.get('display'), dict) else {}\n"
        "if not raw_display.get('language'):\n"
        "    display = cfg.get('display') if isinstance(cfg.get('display'), dict) else {}\n"
        "    display['language'] = 'zh'\n"
        "    cfg['display'] = display\n"
        "    preserve.add(('display', 'language'))\n"
        f"if {apply_first_boot_defaults!r}:\n"
        "    raw_plugins = raw.get('plugins') if isinstance(raw.get('plugins'), dict) else {}\n"
        "    if 'disabled' not in raw_plugins:\n"
        "        plugins = cfg.get('plugins') if isinstance(cfg.get('plugins'), dict) else {}\n"
        f"        plugins['disabled'] = list({disabled_list_repr})\n"
        "        cfg['plugins'] = plugins\n"
        "        preserve.add(('plugins', 'disabled'))\n"
        "    raw_curator = raw.get('curator') if isinstance(raw.get('curator'), dict) else {}\n"
        "    if 'enabled' not in raw_curator:\n"
        "        curator = cfg.get('curator') if isinstance(cfg.get('curator'), dict) else {}\n"
        "        curator['enabled'] = False\n"
        "        cfg['curator'] = curator\n"
        "        preserve.add(('curator', 'enabled'))\n"
        "save_config(cfg, preserve_keys=preserve or None)\n"
        "print('webapp config updated:', webapp['host'], webapp['port'], 'lang=', (cfg.get('display') or {}).get('language'))\n"
    )
    venv_py: Path | None = None
    install_id = hashlib.sha256(str(INSTALL_DIR.resolve()).encode("utf-8")).hexdigest()[:16]
    facts = HERMES_HOME / "installs" / install_id / "facts.json"
    if facts.is_file():
        try:
            facts_data = json.loads(facts.read_text(encoding="utf-8"))
            env_dir = facts_data.get("packages", {}).get("venv", {}).get("environment")
            if env_dir:
                cand = Path(env_dir) / "bin" / "python"
                if cand.is_file():
                    venv_py = cand
        except (OSError, ValueError):
            pass
    if venv_py is None:
        for cand in (INSTALL_DIR / ".venv" / "bin" / "python", INSTALL_DIR / ".hermes" / "venv" / "bin" / "python"):
            if cand.is_file():
                venv_py = cand
                break
    if venv_py is not None:
        rc = run_logged_cmd([str(venv_py), "-c", py_script], env, emit, cwd=INSTALL_DIR)
        if rc == 0:
            if apply_first_boot_defaults:
                try:
                    DEFAULTS_APPLIED_FILE.write_text("1\n", encoding="utf-8")
                except OSError:
                    pass
                emit("已应用首次 NAS 极简默认项：界面简体中文 (zh)、按需禁用 4 个未配置默认插件与后台技能整理（可在 Web 随时开启）")
            return
    cfg_path = HERMES_HOME / "config.yaml"
    HERMES_HOME.mkdir(parents=True, exist_ok=True)
    text = cfg_path.read_text(encoding="utf-8", errors="replace") if cfg_path.is_file() else ""
    lines = text.splitlines()
    out: list[str] = []
    skip_webapp = False
    for line in lines:
        if not line.startswith(" ") and not line.startswith("\t") and line.strip().startswith("webapp:"):
            skip_webapp = True
            continue
        if skip_webapp:
            if line.strip() == "" or line.startswith(" ") or line.startswith("\t"):
                continue
            skip_webapp = False
        out.append(line)
    out.extend([
        "",
        "webapp:",
        "  enabled: true",
        "  host: 0.0.0.0",
        f"  port: {port}",
        "",
    ])
    if "display:" not in text:
        out.extend([
            "display:",
            "  language: zh",
            "",
        ])
    cfg_path.write_text("\n".join(out), encoding="utf-8")
    emit(f"已写入 Webapp 监听配置: 0.0.0.0:{port}")


def apply_pending_password(env: dict[str, str], settings: dict[str, str], emit) -> None:
    if not PENDING_PASS_FILE.is_file():
        return
    password = PENDING_PASS_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    secret = password[0] if password else ""
    if not secret:
        PENDING_PASS_FILE.unlink(missing_ok=True)
        return
    username = settings.get("HERMES_USERNAME", "admin").strip() or "admin"
    emit(f"正在配置 Web 工作台登录账号 ({username})...")
    rc = run_logged_cmd(
        [str(hermes_bin()), "webapp", "password", "--username", username, "--password-stdin"],
        env,
        emit,
        cwd=INSTALL_DIR,
        input_text=secret + "\n",
    )
    if rc == 0:
        PENDING_PASS_FILE.unlink(missing_ok=True)
        emit("管理员登录凭据已安全写入（scrypt 哈希，临时明文已清除）")
    else:
        raise RuntimeError(f"设置管理员密码失败 (exit {rc})")


def has_configured_auth() -> bool:
    cfg_path = HERMES_HOME / "config.yaml"
    if not cfg_path.is_file():
        return False
    return "password_hash:" in cfg_path.read_text(encoding="utf-8", errors="replace")


def relocate_seed_paths(old_prefix: str, new_prefix: str, emit, old_install_id: str = "") -> None:
    """Rewrite absolute build-time prefix & pm install_id in extracted wrappers, symlinks, and metadata."""
    new_prefix = str(Path(new_prefix).resolve())
    new_install_id = hashlib.sha256(str(INSTALL_DIR.resolve()).encode("utf-8")).hexdigest()[:16]
    if not old_prefix or (old_prefix == new_prefix and (not old_install_id or old_install_id == new_install_id)):
        return
    emit(f"正在适配本机安装路径 ({new_prefix}, install_id={new_install_id})...")

    installs_root = HERMES_HOME / "installs"
    if old_install_id and old_install_id != new_install_id and (installs_root / old_install_id).is_dir():
        dst_install = installs_root / new_install_id
        if dst_install.exists():
            shutil.rmtree(dst_install)
        (installs_root / old_install_id).rename(dst_install)

    replacements: list[tuple[str, str]] = [(old_prefix, new_prefix)]
    if old_install_id and old_install_id != new_install_id:
        replacements.append((old_install_id, new_install_id))
    byte_repls = [(a.encode("utf-8"), b.encode("utf-8")) for a, b in replacements]

    roots = [
        HERMES_HOME / "installs",
        INSTALL_DIR / ".hermes",
        INSTALL_DIR / ".venv",
        HOME_DIR / ".local" / "bin",
    ]
    patched_files = 0
    patched_links = 0

    def rewrite_str(val: str) -> str:
        out = val
        for a, b in replacements:
            out = out.replace(a, b)
        return out

    for root in roots:
        if not root.exists():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            for name in list(dirnames):
                p = dp / name
                if p.is_symlink():
                    target = os.readlink(p)
                    new_target = rewrite_str(target)
                    if new_target != target:
                        p.unlink()
                        p.symlink_to(new_target)
                        patched_links += 1
                    dirnames.remove(name)
            for name in filenames:
                p = dp / name
                if p.is_symlink():
                    target = os.readlink(p)
                    new_target = rewrite_str(target)
                    if new_target != target:
                        p.unlink()
                        p.symlink_to(new_target)
                        patched_links += 1
                    continue
                try:
                    st = p.stat()
                    if st.st_size == 0 or st.st_size > 2 * 1024 * 1024:
                        continue
                    raw = p.read_bytes()
                    if b"\x00" in raw:
                        continue
                    updated = raw
                    for old_b, new_b in byte_repls:
                        if old_b in updated:
                            updated = updated.replace(old_b, new_b)
                    if updated != raw:
                        p.write_bytes(updated)
                        os.chmod(p, st.st_mode)
                        patched_files += 1
                except OSError:
                    continue

    for rel_file in (
        INSTALL_DIR / ".hermes-bootstrap-complete",
        INSTALL_DIR / "install-stamp.json",
    ):
        if rel_file.is_file() and not rel_file.is_symlink():
            try:
                raw = rel_file.read_bytes()
                updated = raw
                for old_b, new_b in byte_repls:
                    updated = updated.replace(old_b, new_b)
                if updated != raw:
                    rel_file.write_bytes(updated)
                    patched_files += 1
            except OSError:
                pass

    emit(f"路径适配完成（已修正 {patched_files} 个文件、{patched_links} 个符号链接）")


def extract_full_seed(env: dict[str, str], settings: dict[str, str], state: PortalState) -> None:
    archive = find_full_seed_archive()
    if archive is None:
        raise RuntimeError("未找到离线种子归档文件")
    state.set_step(0, f"正在解压离线预装包 ({archive.name})，无需联网...")
    if archive.name.endswith(".xz") and shutil.which("tar", path=env["PATH"]) and shutil.which("xz", path=env["PATH"]):
        rc_ext = run_logged_cmd(["tar", "-xJf", str(archive), "-C", str(VAR_DIR)], env, state.emit)
        if rc_ext != 0:
            raise RuntimeError(f"解压离线种子失败 (tar exit {rc_ext})")
    else:
        mode = "r:xz" if archive.name.endswith(".xz") else "r:gz"
        with tarfile.open(archive, mode) as tf:
            tf.extractall(path=VAR_DIR)
    state.set_step(1, "正在适配本机数据目录与虚拟环境路径...")
    meta_file = VAR_DIR / ".seed-meta.json"
    if meta_file.is_file():
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        relocate_seed_paths(
            meta.get("build_var_dir", ""),
            str(VAR_DIR),
            state.emit,
            old_install_id=meta.get("build_install_id", ""),
        )
    state.set_step(2, "正在准备数据目录与默认配置文件...")
    for sub in ("cron", "sessions", "logs", "pairing", "hooks", "image_cache", "audio_cache", "memories", "skills"):
        (HERMES_HOME / sub).mkdir(parents=True, exist_ok=True)
    env_file = HERMES_HOME / ".env"
    if not env_file.is_file():
        example = INSTALL_DIR / ".env.example"
        if example.is_file():
            shutil.copy2(example, env_file)
        else:
            env_file.touch()
        os.chmod(env_file, 0o600)
    cfg_file = HERMES_HOME / "config.yaml"
    if not cfg_file.is_file():
        example_cfg = INSTALL_DIR / "cli-config.yaml.example"
        if example_cfg.is_file():
            shutil.copy2(example_cfg, cfg_file)
    state.set_step(3, "正在校验 Hermes 运行时与预编译 Webapp...")
    rc = run_logged_cmd([str(hermes_bin()), "--version"], env, state.emit, cwd=INSTALL_DIR)
    if rc != 0:
        raise RuntimeError(f"离线预装环境自检失败 (exit {rc})，可点击重试或检查日志")
    state.emit("离线预装环境部署并自检通过！")


def run_online_bootstrap(env: dict[str, str], settings: dict[str, str], state: PortalState) -> None:
    # Fast resume: if hermes CLI genuinely runs and only dist-webapp was missing,
    # unpack our bundled static dist-webapp immediately without re-running install.sh!
    if is_hermes_cli_installed(env) and not webapp_dist_ready() and WEBAPP_DIST_ARCHIVE.is_file():
        state.set_step(3, "检测到核心环境已就绪，直接装配内置预编译 Webapp 前端...")
        if install_bundled_webapp_dist(state.emit):
            return

    if hermes_bin().is_file() and not is_hermes_cli_installed(env):
        state.emit("检测到残留的损坏/半截运行环境（启动器自检未通过），将自动执行官方修复引导...")

    if not shutil.which("git", path=env["PATH"]):
        raise RuntimeError("宿主机未检测到 git 命令，无法拉取上游仓库。请安装 git 或改用 Full 全量离线预装 .fpk。")
    if not shutil.which("curl", path=env["PATH"]):
        raise RuntimeError("宿主机未检测到 curl 命令，无法下载依赖。")

    state.set_step(0, "正在校验内置 uv 并从上游拉取 Hermes Agent 源码...")
    stage_bundled_uv(state.emit)
    preseed_declined_packages(state.emit)
    channel = settings.get("HERMES_CHANNEL", "stable")

    def track_stage(line: str) -> None:
        low = line.lower()
        if "downloading python" in low or "installing dependencies" in low or "preparing the isolated hermes runtime" in low:
            state.set_step(1, "正在安装独立 Python 3.14 与核心依赖包...")
        elif "building the hermes command" in low or "syncing bundled skills" in low or "installed default plugin" in low:
            state.set_step(2, "正在同步内置 Skills、默认插件与启动命令...")

    install_env = dict(env)
    mirror = settings.get("HERMES_MIRROR", "direct")
    pypi_index = resolve_pypi_index(settings)
    if pypi_index:
        install_env["UV_INDEX_URL"] = pypi_index
        install_env["PIP_INDEX_URL"] = pypi_index
        install_env["UV_NO_CONFIG"] = "1"
        install_env["PIP_CONFIG_FILE"] = "/dev/null"
        state.emit(f"Python 依赖下载使用 PyPI 镜像：{pypi_index}")
    else:
        install_env.pop("UV_INDEX_URL", None)
        install_env.pop("PIP_INDEX_URL", None)

    rc = run_logged_cmd(
        [
            "bash",
            str(INSTALL_SCRIPT),
            "--non-interactive",
            "--dir",
            str(INSTALL_DIR),
            "--hermes-home",
            str(HERMES_HOME),
            "--channel",
            channel,
            "--skip-browser",
            "--skip-computer-use",
            "--no-gateway-service",
        ],
        install_env,
        state.emit,
        on_line=track_stage,
    )
    if rc != 0:
        raise RuntimeError(f"官方引导安装失败 (exit {rc})。如为国内网络问题，请选择可信下载镜像或填写 HTTP 代理后重试。")

    state.set_step(3, "正在装配 Hermes Desktop Webapp 前端与安全鉴权...")
    if not webapp_dist_ready():
        if not install_bundled_webapp_dist(state.emit):
            state.emit("未附带预编译静态前端，回退为本机编译 Webapp...")
            rc = run_logged_cmd([str(hermes_bin()), "webapp", "--build-only"], env, state.emit, cwd=INSTALL_DIR)
            if rc != 0:
                raise RuntimeError(f"Webapp 前端构建失败 (exit {rc})")


def resolve_pypi_index(settings: dict[str, str]) -> str:
    """Resolve the selected mirror once, including built-in and custom indexes."""
    mirror = settings.get("HERMES_MIRROR", "direct")
    if mirror == "direct":
        return ""
    built_in = {
        "huawei": "https://repo.huaweicloud.com/repository/pypi/simple/",
        "aliyun": "https://mirrors.aliyun.com/pypi/simple/",
        "tencent": "https://mirrors.cloud.tencent.com/pypi/simple/",
    }
    if mirror in built_in:
        return built_in[mirror]
    return settings.get("HERMES_PYPI_INDEX", "").strip() if mirror == "custom" else ""


def run_upstream_update(env: dict[str, str], settings: dict[str, str], state: PortalState) -> None:
    channel = settings.get("HERMES_CHANNEL", "stable")
    state.set_step(1, f"正在执行官方 hermes update 原地更新（通道: {channel}，保留全部数据与记忆）...")
    rc = run_logged_cmd(
        [
            str(hermes_bin()),
            "update",
            "--yes",
            "--channel",
            channel,
            "--no-gateway-restart",
        ],
        env,
        state.emit,
        cwd=INSTALL_DIR,
    )
    if rc != 0:
        raise RuntimeError(f"hermes update 执行失败 (exit {rc})，旧版本数据未受损，可重试或跳过更新直接启动。")
    state.set_step(3, "正在同步预编译 Webapp 前端与安全鉴权...")
    if not install_bundled_webapp_dist(state.emit):
        if not webapp_dist_ready():
            rc2 = run_logged_cmd([str(hermes_bin()), "webapp", "--build-only"], env, state.emit, cwd=INSTALL_DIR)
            if rc2 != 0:
                raise RuntimeError(f"更新后重建 Webapp 前端失败 (exit {rc2})")
    TRIGGER_UPDATE_FILE.unlink(missing_ok=True)
    state.emit("官方 hermes update 原地更新完成！")


def find_venv_python() -> Path | None:
    install_id = hashlib.sha256(str(INSTALL_DIR.resolve()).encode("utf-8")).hexdigest()[:16]
    facts = HERMES_HOME / "installs" / install_id / "facts.json"
    if facts.is_file():
        try:
            facts_data = json.loads(facts.read_text(encoding="utf-8"))
            env_dir = facts_data.get("packages", {}).get("venv", {}).get("environment")
            if env_dir:
                cand = Path(env_dir) / "bin" / "python"
                if cand.is_file():
                    return cand
        except (OSError, ValueError):
            pass
    for cand in (INSTALL_DIR / ".venv" / "bin" / "python", INSTALL_DIR / ".hermes" / "venv" / "bin" / "python"):
        if cand.is_file():
            return cand
    return None


def install_lowmem_venv_hook(emit) -> None:
    """Install a non-invasive .pth hook in the venv site-packages so `python3 -I` still loads
    periodic gc.collect() + malloc_trim(0) when HERMES_FNOS_LOWMEM=1 without touching git files."""
    src_mod = LOWMEM_PYTHONPATH / "sitecustomize.py"
    if not src_mod.is_file():
        return
    venv_py = find_venv_python()
    if venv_py is None:
        return
    venv_root = venv_py.parent.parent
    for sp in venv_root.glob("lib/python*/site-packages"):
        if not sp.is_dir():
            continue
        try:
            dst_mod = sp / "_hermes_fnos_lowmem.py"
            dst_pth = sp / "_hermes_fnos_lowmem.pth"
            src_bytes = src_mod.read_bytes()
            if not dst_mod.is_file() or dst_mod.read_bytes() != src_bytes:
                dst_mod.write_bytes(src_bytes)
            pth_content = "import _hermes_fnos_lowmem\n"
            if not dst_pth.is_file() or dst_pth.read_text(encoding="utf-8", errors="replace") != pth_content:
                dst_pth.write_text(pth_content, encoding="utf-8")
            return
        except OSError as exc:
            emit(f"提示：跳过低内存 venv 钩子 ({exc})")
            return


def finalize_configuration(env: dict[str, str], settings: dict[str, str], emit) -> None:
    install_bundled_webapp_dist(emit)
    active_dist = resolve_active_webapp_dist()
    if active_dist is not None:
        env["HERMES_WEBAPP_DIST"] = str(active_dist)
    ensure_workspace_link(emit)
    install_lowmem_venv_hook(emit)
    patch_webapp_config(env, settings, emit)
    apply_pending_password(env, settings, emit)
    if not has_configured_auth():
        raise RuntimeError("未检测到登录密码配置。请在飞牛「应用中心 → Hermes Agent → 配置」中设置管理员密码后重启。")


STEPS_BY_MODE = {
    "seed": [
        "解压离线预装包",
        "适配本机路径与虚拟环境",
        "初始化数据目录",
        "配置 Webapp 与安全鉴权",
        "启动官方工作台",
    ],
    "bootstrap": [
        "准备 uv 与上游源码",
        "安装 Python 3.14 与依赖",
        "同步 Skills 与默认插件",
        "装配预编译 Webapp 与鉴权",
        "启动官方工作台",
    ],
    "update": [
        "检查当前实例状态",
        "执行官方 hermes update",
        "迁移配置与内置技能",
        "同步 Webapp 与安全鉴权",
        "重启官方工作台",
    ],
}


class PortalState:
    def __init__(self, mode: str) -> None:
        self.lock = threading.Lock()
        self.mode = mode  # "seed" | "bootstrap" | "update"
        self.status = "running"  # "running" | "error" | "handing_off"
        self.step_index = 0
        self.steps = list(STEPS_BY_MODE.get(mode, STEPS_BY_MODE["bootstrap"]))
        self.phase = "正在初始化运行环境..."
        self.error = ""
        self.started_at = time.time()
        self.logs: collections.deque[str] = collections.deque(maxlen=400)
        self.ready_to_handoff = threading.Event()
        self.retry_event = threading.Event()
        self.skip_update = False

    def emit(self, line: str) -> None:
        clean = strip_ansi(line)
        clean = portal_auth.redact_url_credentials(clean)
        log_line(clean)
        with self.lock:
            self.logs.append(f"[{time.strftime('%H:%M:%S')}] {clean}")

    def set_step(self, index: int, phase: str) -> None:
        with self.lock:
            if index > self.step_index:
                self.step_index = index
            self.phase = phase
        self.emit(f"==> {phase}")

    def set_error(self, err: str) -> None:
        clean_error = portal_auth.redact_url_credentials(strip_ansi(err))
        with self.lock:
            self.status = "error"
            self.error = clean_error
        self.emit(f"✗ {clean_error}")

    def set_handing_off(self) -> None:
        with self.lock:
            self.step_index = len(self.steps) - 1
            self.status = "handing_off"
            self.phase = "环境已就绪，正在切换至 Hermes Agent 官方登录页..."
        self.emit("✓ 初始化完成，正在移交端口给 Hermes Agent...")
        self.ready_to_handoff.set()

    def snapshot(self) -> dict:
        settings = current_settings()
        with self.lock:
            return {
                "mode": self.mode,
                "status": self.status,
                "step_index": self.step_index,
                "steps": self.steps,
                "phase": self.phase,
                "error": self.error,
                "elapsed_sec": int(time.time() - self.started_at),
                "logs": list(self.logs),
                "proxy_configured": bool(settings["HERMES_PROXY"]),
                "mirror": settings.get("HERMES_MIRROR", "direct"),
                "has_custom_pypi_index": settings.get("HERMES_MIRROR") == "custom" and bool(settings.get("HERMES_PYPI_INDEX", "")),
                "channel": settings["HERMES_CHANNEL"],
                "port": settings["HERMES_PORT"],
                "can_skip_update": self.mode == "update" and is_hermes_installed(),
                "has_seed": find_full_seed_archive() is not None,
            }


# Styled 1:1 after Hermes Agent's official @nous-research/ui login surface (hermes_cli/dashboard_auth/login_page.py)
PORTAL_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hermes Agent — 正在准备运行环境</title>
<style>
  :root {
    --background-base: #170d02;
    --background: #170d02;
    --midground: #ffac02;
    --foreground: #ffffff;
    --muted: rgba(255, 255, 255, 0.62);
    --hairline: rgba(255, 172, 2, 0.18);
    --hairline-strong: rgba(255, 172, 2, 0.38);
    --err: #ff6b57;
    --ok: #6ee7b7;
  }

  *, *::before, *::after { box-sizing: border-box; }

  html, body {
    margin: 0;
    padding: 0;
    min-height: 100%;
    background: var(--background-base);
    color: var(--foreground);
    font-family: "Mona Sans", "PingFang SC", "Microsoft YaHei", system-ui, -apple-system, "Segoe UI", sans-serif;
    font-size: 14px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
  }

  /* Official Hermes @nous-research/ui subtle dot-grid + warm amber top glow */
  body {
    background-image:
      radial-gradient(ellipse at top, rgba(255, 172, 2, 0.08) 0%, transparent 55%),
      repeating-conic-gradient(rgba(255, 172, 2, 0.04) 0% 25%, transparent 0% 50%);
    background-size: auto, 3px 3px;
    background-attachment: fixed;
    display: grid;
    place-items: center;
    padding: clamp(1.25rem, 4vh, 3.5rem) 1rem;
  }

  main {
    width: 100%;
    max-width: 780px;
    animation: slide-up 0.45s ease-out both;
  }

  @keyframes slide-up {
    from { opacity: 0; transform: translateY(6px); }
    to   { opacity: 1; transform: translateY(0); }
  }

  .brand {
    text-align: center;
    margin-bottom: 1.4rem;
    font-family: "Oswald", "DIN Alternate", "Arial Narrow", system-ui, sans-serif;
    font-weight: 600;
    font-size: 1.05rem;
    letter-spacing: 0.32em;
    text-transform: uppercase;
    color: var(--midground);
  }
  .brand .dot {
    display: inline-block;
    width: 6px;
    height: 6px;
    background: var(--midground);
    margin: 0 0.55em 0.18em;
    vertical-align: middle;
    border-radius: 1px;
  }

  .card {
    position: relative;
    padding: 1.85rem 1.85rem 1.65rem;
    background: rgba(255, 255, 255, 0.02);
    border: 1px solid var(--hairline);
    box-shadow:
      inset 1px 1px 0 0 rgba(255, 255, 255, 0.05),
      inset -1px -1px 0 0 rgba(0, 0, 0, 0.45),
      0 24px 60px -20px rgba(0, 0, 0, 0.65);
  }

  .top-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin-bottom: 0.5rem;
  }

  h1 {
    margin: 0;
    font-family: "Oswald", "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    font-weight: 600;
    font-size: 1.45rem;
    letter-spacing: 0.04em;
    color: var(--foreground);
  }

  .badge {
    font-size: 11px;
    font-weight: 600;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    padding: 3px 10px;
    border: 1px solid var(--hairline-strong);
    color: var(--midground);
    background: rgba(255, 172, 2, 0.08);
  }
  .badge.err {
    border-color: rgba(255, 107, 87, 0.5);
    color: var(--err);
    background: rgba(255, 107, 87, 0.1);
  }
  .badge.ok {
    border-color: rgba(110, 231, 183, 0.45);
    color: var(--ok);
    background: rgba(110, 231, 183, 0.1);
  }

  .subtitle {
    margin: 0 0 1.25rem;
    color: var(--muted);
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 13.5px;
  }
  .phase-wrap { display: flex; align-items: center; gap: 10px; }
  .elapsed { font-variant-numeric: tabular-nums; font-size: 12px; color: rgba(255, 172, 2, 0.72); }

  .spinner {
    width: 13px;
    height: 13px;
    border: 2px solid rgba(255, 172, 2, 0.25);
    border-top-color: var(--midground);
    border-radius: 50%;
    animation: spin 0.85s linear infinite;
    flex: none;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  /* 5-step horizontal editorial stepper */
  .steps {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 8px;
    margin-bottom: 1.25rem;
  }
  @media (max-width: 640px) {
    .steps { grid-template-columns: 1fr; gap: 6px; }
  }
  .step {
    padding: 8px 10px;
    border: 1px solid rgba(255, 172, 2, 0.14);
    background: rgba(0, 0, 0, 0.22);
    font-size: 12px;
    color: rgba(255, 255, 255, 0.45);
    display: flex;
    align-items: center;
    gap: 7px;
    transition: border-color .2s, color .2s, background .2s;
  }
  .step .idx {
    width: 18px;
    height: 18px;
    flex: none;
    display: grid;
    place-items: center;
    font-size: 11px;
    font-weight: 700;
    border: 1px solid rgba(255, 172, 2, 0.25);
    color: rgba(255, 172, 2, 0.65);
  }
  .step.done {
    border-color: rgba(255, 172, 2, 0.35);
    color: rgba(255, 255, 255, 0.86);
  }
  .step.done .idx {
    background: rgba(255, 172, 2, 0.18);
    border-color: var(--midground);
    color: var(--midground);
  }
  .step.active {
    border-color: var(--midground);
    background: rgba(255, 172, 2, 0.09);
    color: #fff;
  }
  .step.active .idx {
    background: var(--midground);
    border-color: var(--midground);
    color: #170d02;
  }
  .step.failed {
    border-color: rgba(255, 107, 87, 0.6);
    background: rgba(255, 107, 87, 0.08);
    color: #ffd5cf;
  }
  .step.failed .idx {
    background: var(--err);
    border-color: var(--err);
    color: #170d02;
  }

  .errbox {
    display: none;
    margin: 0 0 1rem;
    padding: 11px 14px;
    border: 1px solid rgba(255, 107, 87, 0.45);
    background: rgba(255, 107, 87, 0.09);
    color: #ffd5cf;
    font-size: 13px;
  }

  .log-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 6px;
    font-size: 12px;
    color: var(--muted);
  }
  .log-actions { display: flex; gap: 8px; }
  .ghost-btn {
    background: transparent;
    border: 1px solid var(--hairline);
    color: rgba(255, 255, 255, 0.78);
    padding: 3px 10px;
    font-size: 11.5px;
    cursor: pointer;
    letter-spacing: 0.04em;
  }
  .ghost-btn:hover { border-color: var(--hairline-strong); color: var(--midground); }

  pre {
    margin: 0;
    height: 290px;
    overflow: auto;
    background: #0d0701;
    border: 1px solid var(--hairline);
    padding: 12px 14px;
    font: 12px/1.55 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    color: rgba(255, 241, 214, 0.86);
    white-space: pre-wrap;
    word-break: break-all;
  }
  pre.collapsed { display: none; }

  .controls {
    display: none;
    margin-top: 1.25rem;
    padding-top: 1.15rem;
    border-top: 1px solid var(--hairline);
    gap: 10px;
    flex-wrap: wrap;
    align-items: end;
  }
  .field {
    display: flex;
    flex-direction: column;
    gap: 5px;
    flex: 1;
    min-width: 200px;
  }
  label {
    font-size: 11.5px;
    letter-spacing: 0.06em;
    color: rgba(255, 172, 2, 0.82);
  }
  input, select {
    height: 38px;
    padding: 0 11px;
    border: 1px solid var(--hairline-strong);
    background: #0d0701;
    color: var(--foreground);
    font: inherit;
    outline: none;
  }
  input:focus, select:focus { border-color: var(--midground); }

  .btn {
    height: 38px;
    padding: 0 18px;
    border: 1px solid var(--midground);
    background: var(--midground);
    color: #170d02;
    font-weight: 700;
    font-size: 13px;
    letter-spacing: 0.06em;
    cursor: pointer;
    box-shadow: inset -1px -1px 0 rgba(0,0,0,.35), inset 1px 1px 0 rgba(255,255,255,.35);
  }
  .btn:hover { filter: brightness(1.06); }
  .btn.sec {
    background: transparent;
    color: var(--foreground);
    border-color: var(--hairline-strong);
    box-shadow: none;
  }
  .btn.sec:hover { border-color: var(--midground); color: var(--midground); }
  .btn:disabled { opacity: .5; cursor: not-allowed; }

  .foot {
    margin-top: 1rem;
    text-align: center;
    font-size: 12px;
    color: rgba(255, 255, 255, 0.4);
  }
</style>
</head>
<body>
<main>
  <div class="brand">HERMES<span class="dot"></span>AGENT</div>
  <div class="card">
    <div class="top-row">
      <h1 id="title">正在准备原生运行环境</h1>
      <span id="badge" class="badge">初始化中</span>
    </div>
    <div class="subtitle">
      <div class="phase-wrap">
        <span id="spin" class="spinner"></span>
        <span id="phase">正在连接引导服务...</span>
      </div>
      <span id="elapsed" class="elapsed">00:00</span>
    </div>

    <div id="steps" class="steps"></div>
    <div id="errbox" class="errbox"></div>

    <div class="log-bar">
      <span>实时运行日志</span>
      <div class="log-actions">
        <button class="ghost-btn" onclick="copyLogs(this)">复制日志</button>
        <button class="ghost-btn" onclick="toggleLogs(this)">收起日志</button>
      </div>
    </div>
    <pre id="logs">等待日志输出...</pre>

    <div id="controls" class="controls">
      <div class="field">
        <label for="proxy">HTTP / HTTPS 代理（国内网络拉取上游建议填写）</label>
        <input id="proxy" placeholder="例如 http://192.168.1.2:7890（留空直连）">
        <label style="display:flex;align-items:center;gap:8px;margin-top:8px"><input id="clearProxy" type="checkbox" style="width:auto">清除当前已保存代理</label>
      </div>
      <div class="field" style="max-width:190px">
        <label for="mirror">下载加速源</label>
        <select id="mirror">
          <option value="direct">直连官方源</option>
          <option value="huawei">华为云 PyPI</option>
          <option value="aliyun">阿里云 PyPI</option>
          <option value="tencent">腾讯云 PyPI</option>
          <option value="custom">自定义镜像</option>
        </select>
      </div>
      <div class="field">
        <label for="pypiIndex">自定义 PyPI simple 地址（可选）</label>
        <input id="pypiIndex" placeholder="https://mirrors.aliyun.com/pypi/simple/">
      </div>
      <div class="field" style="max-width:170px">
        <label for="channel">上游更新通道</label>
        <select id="channel">
          <option value="stable">stable（稳定版）</option>
          <option value="main">main（开发分支）</option>
        </select>
      </div>
      <button id="retryBtn" class="btn" onclick="doRetry()">保存并重试</button>
      <button id="skipBtn" class="btn sec" style="display:none" onclick="doSkip()">跳过更新启动旧版</button>
    </div>
  </div>
  <div class="foot">飞牛 fnOS 原生应用 · 独立 Python 3.14 沙箱 · 完成后将自动跳转至 Hermes 官方登录页</div>
</main>
<script>
let initializedForm = false;
let handoffStarted = false;

function fmtTime(sec) {
  const m = String(Math.floor((sec || 0) / 60)).padStart(2, '0');
  const s = String((sec || 0) % 60).padStart(2, '0');
  return m + ':' + s;
}

function renderSteps(steps, idx, status) {
  const el = document.getElementById('steps');
  if (!Array.isArray(steps) || !steps.length) return;
  el.innerHTML = steps.map((label, i) => {
    let cls = 'step';
    let mark = String(i + 1);
    if (status === 'handing_off' || i < idx) {
      cls += ' done';
      mark = '✓';
    } else if (i === idx) {
      cls += (status === 'error') ? ' failed' : ' active';
      if (status === 'error') mark = '!';
    }
    return '<div class="' + cls + '"><span class="idx">' + mark + '</span><span>' + label + '</span></div>';
  }).join('');
}

async function poll() {
  try {
    const res = await fetch('/api/status', { cache: 'no-store' });
    if (!res.ok) throw new Error('status ' + res.status);
    const data = await res.json();
    if (!initializedForm) {
      document.getElementById('proxy').placeholder = data.proxy_configured ? '当前已配置代理，输入新地址可替换，留空保持不变' : '例如 http://192.168.1.2:7890（留空直连）';
      document.getElementById('channel').value = data.channel || 'stable';
      document.getElementById('mirror').value = data.mirror || 'direct';
      initializedForm = true;
    }

    const titleMap = {
      seed: '正在离线部署预装环境',
      bootstrap: '正在初始化 Hermes Agent',
      update: '正在执行官方原地更新'
    };
    document.getElementById('title').textContent = titleMap[data.mode] || '正在准备运行环境';
    document.getElementById('phase').textContent = data.phase || '';
    document.getElementById('elapsed').textContent = '已耗时 ' + fmtTime(data.elapsed_sec);
    renderSteps(data.steps, data.step_index, data.status);

    const logEl = document.getElementById('logs');
    const atBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 48;
    logEl.textContent = (data.logs && data.logs.length) ? data.logs.join('\\n') : '等待日志输出...';
    if (atBottom) logEl.scrollTop = logEl.scrollHeight;

    const badge = document.getElementById('badge');
    const spin = document.getElementById('spin');
    const errbox = document.getElementById('errbox');
    const controls = document.getElementById('controls');

    if (data.status === 'error') {
      badge.textContent = '需要处理';
      badge.className = 'badge err';
      spin.style.display = 'none';
      errbox.style.display = 'block';
      errbox.textContent = data.error || '执行失败';
      controls.style.display = 'flex';
      document.getElementById('skipBtn').style.display = data.can_skip_update ? 'inline-block' : 'none';
    } else if (data.status === 'handing_off') {
      badge.textContent = '即将进入工作台';
      badge.className = 'badge ok';
      spin.style.display = 'inline-block';
      errbox.style.display = 'none';
      controls.style.display = 'none';
      handoffStarted = true;
      setTimeout(() => location.reload(), 2200);
      return;
    } else {
      badge.textContent = data.mode === 'update' ? 'UPDATING' : (data.mode === 'seed' ? 'OFFLINE DEPLOY' : 'BOOTSTRAPPING');
      badge.className = 'badge';
      spin.style.display = 'inline-block';
      errbox.style.display = 'none';
      controls.style.display = 'none';
    }
  } catch (e) {
    if (handoffStarted) {
      setTimeout(() => location.reload(), 1400);
      return;
    }
  }
  setTimeout(poll, 1200);
}

function toggleLogs(btn) {
  const el = document.getElementById('logs');
  const collapsed = el.classList.toggle('collapsed');
  btn.textContent = collapsed ? '展开日志' : '收起日志';
}

async function copyLogs(btn) {
  const txt = document.getElementById('logs').textContent || '';
  try {
    await navigator.clipboard.writeText(txt);
    btn.textContent = '已复制';
    setTimeout(() => { btn.textContent = '复制日志'; }, 1500);
  } catch (e) {
    btn.textContent = '复制失败';
  }
}

async function doRetry() {
  const btn = document.getElementById('retryBtn');
  btn.disabled = true;
  try {
    await fetch('/api/retry', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        proxy: document.getElementById('proxy').value.trim(),
        clear_proxy: document.getElementById('clearProxy').checked,
        channel: document.getElementById('channel').value,
        mirror: document.getElementById('mirror').value,
        pypi_index: document.getElementById('pypiIndex').value.trim()
      })
    });
  } finally {
    btn.disabled = false;
  }
}

async function doSkip() {
  await fetch('/api/skip-update', { method: 'POST' });
}

poll();
</script>
</body>
</html>
"""


class ReusableHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


PORTAL_LOGIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Hermes Agent 门户登录</title><style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#170d02;color:#fff;font:15px system-ui,-apple-system,"Microsoft YaHei",sans-serif}.card{width:min(360px,calc(100% - 40px));padding:28px;border:1px solid rgba(255,172,2,.3);border-radius:16px;background:#211406;box-sizing:border-box}h1{font-size:20px;margin:0 0 8px}p{color:#bbb;margin:0 0 22px}label{display:block;margin:14px 0 6px}input,button{width:100%;box-sizing:border-box;padding:11px;border-radius:8px;border:1px solid #76531d;background:#170d02;color:white;font:inherit}button{margin-top:18px;background:#ffac02;color:#211406;font-weight:700;cursor:pointer}#error{color:#ff8d78;min-height:1.4em;margin-top:12px}</style></head><body><form class="card" id="login"><h1>Hermes Agent</h1><p>请使用配置的管理员账号和密码继续。</p><label for="username">管理员账号</label><input id="username" autocomplete="username" required><label for="password">管理员密码</label><input id="password" type="password" autocomplete="current-password" required><button>登录</button><div id="error" role="alert"></div></form><script>document.getElementById('login').addEventListener('submit',async e=>{e.preventDefault();const error=document.getElementById('error');try{const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:document.getElementById('username').value,password:document.getElementById('password').value})});if(!r.ok)throw new Error('账号或密码错误，或尝试次数过多');location.reload()}catch(err){error.textContent=err.message}})</script></body></html>"""


def make_portal_handler(state: PortalState):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def _send_json(self, code: int, payload: dict, headers: dict[str, str] | None = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self, limit: int = 16384) -> dict:
            try:
                length = int(self.headers.get("Content-Length", "0") or "0")
            except ValueError:
                return {}
            if length < 0 or length > limit:
                return {}
            try:
                value = json.loads(self.rfile.read(length).decode("utf-8", errors="replace")) if length else {}
            except (ValueError, UnicodeError):
                return {}
            return value if isinstance(value, dict) else {}

        def _has_portal_session(self) -> bool:
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers.get("Cookie", ""))
            except Exception:
                return False
            morsel = cookies.get("hermes_portal_session")
            return bool(morsel and portal_auth.valid_session_cookie(morsel.value))

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return False
            parsed_origin = urllib.parse.urlsplit(origin)
            host = self.headers.get("Host", "").lower()
            return parsed_origin.scheme in {"http", "https"} and parsed_origin.netloc.lower() == host

        def do_GET(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path == "/api/status":
                if not self._has_portal_session():
                    self._send_json(401, {"error": "authentication required"})
                    return
                self._send_json(200, state.snapshot())
                return
            if parsed.path != "/":
                self.send_error(404)
                return
            if not self._has_portal_session():
                body = PORTAL_LOGIN_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = PORTAL_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path not in {"/api/login", "/api/retry", "/api/skip-update"}:
                self._send_json(404, {"error": "not found"})
                return
            if parsed.path == "/api/login":
                data = self._read_json(8192)
                username = str(data.get("username") or "")[:256]
                password = str(data.get("password") or "")[:4096]
                client = self.client_address[0]
                if not portal_auth.authenticate(
                    username, password, current_settings()["HERMES_USERNAME"], PENDING_PASS_FILE, HERMES_HOME / "config.yaml", client
                ):
                    self._send_json(401, {"error": "invalid credentials"})
                    return
                cookie = portal_auth.make_session_cookie()
                self._send_json(200, {"ok": True}, {"Set-Cookie": f"hermes_portal_session={cookie}; Path=/; HttpOnly; SameSite=Strict; Max-Age=900"})
                return
            if not self._has_portal_session():
                self._send_json(401, {"error": "authentication required"})
                return
            if not self._same_origin() or self.headers.get("Sec-Fetch-Site", "same-origin") in {"cross-site", "same-site"}:
                self._send_json(403, {"error": "same-origin request required"})
                return
            data = self._read_json()
            if parsed.path == "/api/retry":
                cfg = current_settings()
                proxy = str(data.get("proxy") or "").strip()
                if data.get("clear_proxy"):
                    cfg["HERMES_PROXY"] = ""
                if proxy:
                    if len(proxy) > 2048 or urllib.parse.urlsplit(proxy).scheme not in {"http", "https"}:
                        self._send_json(400, {"error": "proxy must be an HTTP(S) URL up to 2048 characters"})
                        return
                    cfg["HERMES_PROXY"] = proxy
                if data.get("channel") in ("stable", "main"):
                    cfg["HERMES_CHANNEL"] = data["channel"]
                if data.get("mirror") in ("direct", "huawei", "aliyun", "tencent", "custom"):
                    cfg["HERMES_MIRROR"] = data["mirror"]
                if "pypi_index" in data:
                    custom_index = str(data.get("pypi_index") or "").strip()
                    if custom_index and (not custom_index.startswith("https://") or len(custom_index) > 2048):
                        self._send_json(400, {"error": "PyPI 镜像必须是 HTTPS 地址且不超过 2048 字符"})
                        return
                    if custom_index:
                        cfg["HERMES_PYPI_INDEX"] = custom_index
                    elif cfg["HERMES_MIRROR"] != "custom":
                        cfg["HERMES_PYPI_INDEX"] = ""
                save_env_file(CONFIG_ENV, cfg)
                with state.lock:
                    state.status = "running"
                    state.error = ""
                    state.phase = "正在重试..."
                state.retry_event.set()
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/api/skip-update":
                TRIGGER_UPDATE_FILE.unlink(missing_ok=True)
                state.skip_update = True
                state.retry_event.set()
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "not found"})

    return Handler


def run_portal_task(mode: str, port: int) -> bool:
    """Serve live portal while running seed extraction / online bootstrap / update."""
    state = PortalState(mode)
    try:
        PORTAL_ACTIVE_FILE.write_text(f"{os.getpid()}\n", encoding="utf-8")
    except OSError:
        pass
    server = ReusableHTTPServer(("0.0.0.0", port), make_portal_handler(state))
    srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.4}, daemon=True)
    srv_thread.start()
    state.emit(f"引导/维护页面已就绪: http://0.0.0.0:{port}")

    def worker() -> None:
        while not _SHUTDOWN.is_set():
            settings = current_settings()
            env = build_subprocess_env(settings)
            try:
                if mode == "seed":
                    extract_full_seed(env, settings, state)
                elif mode == "bootstrap":
                    run_online_bootstrap(env, settings, state)
                elif mode == "update":
                    if not state.skip_update:
                        run_upstream_update(env, settings, state)
                state.set_step(3, "正在写入 Webapp 端口、登录鉴权与共享工作区配置...")
                finalize_configuration(env, settings, state.emit)
                state.set_handing_off()
                return
            except Exception as exc:
                state.set_error(str(exc))
                state.retry_event.clear()
                while not _SHUTDOWN.is_set() and not state.retry_event.wait(timeout=0.5):
                    pass
                if _SHUTDOWN.is_set():
                    return
                if state.skip_update and is_hermes_installed():
                    try:
                        finalize_configuration(env, settings, state.emit)
                        state.set_handing_off()
                        return
                    except Exception as exc2:
                        state.set_error(str(exc2))

    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()

    try:
        while not _SHUTDOWN.is_set() and not state.ready_to_handoff.is_set():
            time.sleep(0.3)

        if state.ready_to_handoff.is_set():
            time.sleep(1.2)
        server.shutdown()
        server.server_close()
        worker_thread.join(timeout=5)
        return state.ready_to_handoff.is_set() and not _SHUTDOWN.is_set()
    finally:
        PORTAL_ACTIVE_FILE.unlink(missing_ok=True)


def handle_signal(signum: int, _frame) -> None:
    log_line(f"收到退出信号 ({signum})，正在平滑停止 Hermes Agent...")
    _SHUTDOWN.set()
    with _CHILD_LOCK:
        proc = _CHILD_PROC
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass


def wait_for_update_lock_clear(max_wait_sec: int = 180) -> None:
    """If an in-app `hermes update` is holding the git update lock, wait briefly before respawning."""
    lock_candidates = (
        INSTALL_DIR / ".git" / "hermes-update.lock",
        INSTALL_DIR / ".hermes-update.lock",
    )
    deadline = time.time() + max_wait_sec
    while not _SHUTDOWN.is_set() and time.time() < deadline:
        busy = False
        for lp in lock_candidates:
            if not lp.is_file():
                continue
            try:
                import fcntl
                with lp.open("a+b") as fh:
                    try:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except BlockingIOError:
                        busy = True
            except OSError:
                pass
        if not busy:
            return
        time.sleep(1.5)


def write_gateway_runtime_env(env: dict[str, str], settings: dict[str, str]) -> None:
    """Persist resolved subprocess environment for lightweight watchdog.sh (~2 MB RSS)."""
    export_keys = (
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "TMPDIR",
        "HERMES_HOME",
        "HERMES_RUNTIME_DIR",
        "HERMES_WEBAPP_DIST",
        "HERMES_FNOS_LOWMEM",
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
    unset_keys = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "UV_INDEX_URL", "PIP_INDEX_URL", "UV_NO_CONFIG", "PIP_CONFIG_FILE")
    lines = [
        f"export HERMES_PORT={shlex.quote(settings['HERMES_PORT'])}",
        f"export HERMES_BIN={shlex.quote(str(hermes_bin()))}",
    ]
    for k in export_keys:
        if k in env and env[k] != "":
            lines.append(f"export {k}={shlex.quote(env[k])}")
        elif k in unset_keys:
            lines.append(f"unset {k}")
    RUNTIME_ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = RUNTIME_ENV_FILE.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(RUNTIME_ENV_FILE)


def exec_lightweight_watchdog() -> bool:
    """Replace this ~20 MB Python supervisor in-place with ~2 MB bash watchdog (keeps same PID)."""
    bash_bin = shutil.which("bash") or ("/bin/bash" if os.path.exists("/bin/bash") else "")
    if not bash_bin or not WATCHDOG_SCRIPT.is_file():
        return False
    settings = current_settings()
    env = build_subprocess_env(settings)
    finalize_configuration(env, settings, log_line)
    write_gateway_runtime_env(env, settings)
    log_line("配置与自检完成，移交至轻量 Shell 守护进程（释放 Python 引导器常驻内存）...")
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(bash_bin, [bash_bin, str(WATCHDOG_SCRIPT)])
    return True


def run_gateway_forever() -> int:
    backoff = 2
    while not _SHUTDOWN.is_set():
        settings = current_settings()
        env = build_subprocess_env(settings)
        finalize_configuration(env, settings, log_line)
        log_line(
            f"启动 Hermes Agent 官方 Gateway + Webapp (0.0.0.0:{settings['HERMES_PORT']}, "
            f"MALLOC_ARENA_MAX={env.get('MALLOC_ARENA_MAX')}, HERMES_WEBAPP_DIST={env.get('HERMES_WEBAPP_DIST', '<default>')})..."
        )
        started_at = time.time()
        proc = subprocess.Popen(
            [str(hermes_bin()), "gateway", "run", "--replace"],
            cwd=str(INSTALL_DIR),
            env=env,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        with _CHILD_LOCK:
            global _CHILD_PROC
            _CHILD_PROC = proc
        rc: int | None = None
        try:
            while not _SHUTDOWN.is_set():
                rc = proc.poll()
                if rc is not None:
                    break
                time.sleep(0.5)
            if _SHUTDOWN.is_set() and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        proc.kill()
                    proc.wait(timeout=5)
                return 0
        finally:
            with _CHILD_LOCK:
                if _CHILD_PROC is proc:
                    _CHILD_PROC = None

        if _SHUTDOWN.is_set():
            return 0
        # EX_CONFIG (78) means fatal auth/config refusal — do not spin forever.
        if rc == 78:
            log_line("Hermes Gateway 因配置或鉴权拒绝退出 (exit 78)，停止自动拉起。")
            return 78
        uptime = time.time() - started_at
        if uptime > 60:
            backoff = 2
        log_line(f"Hermes Gateway 已退出 (exit {rc}，运行 {int(uptime)}s)，等待更新锁释放并在 {backoff}s 后自动拉起...")
        wait_for_update_lock_clear()
        for _ in range(backoff * 2):
            if _SHUTDOWN.is_set():
                return 0
            time.sleep(0.5)
        backoff = min(backoff * 2, 60)
    return 0


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    if "--sync-only" in sys.argv[1:]:
        settings = current_settings()
        env = build_subprocess_env(settings)
        finalize_configuration(env, settings, log_line)
        write_gateway_runtime_env(env, settings)
        return 0

    settings = current_settings()
    port = int(settings["HERMES_PORT"])

    if not is_hermes_installed():
        mode = "seed" if find_full_seed_archive() is not None else "bootstrap"
        ok = run_portal_task(mode, port)
        if not ok:
            return 0 if _SHUTDOWN.is_set() else 1
    elif TRIGGER_UPDATE_FILE.is_file():
        ok = run_portal_task("update", port)
        if not ok:
            return 0 if _SHUTDOWN.is_set() else 1

    if _SHUTDOWN.is_set():
        return 0
    if exec_lightweight_watchdog():
        return 0
    return run_gateway_forever()


if __name__ == "__main__":
    sys.exit(main())
