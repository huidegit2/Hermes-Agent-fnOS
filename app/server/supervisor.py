#!/usr/bin/env python3
"""Hermes Agent native fnOS supervisor & first-boot/update portal.

Runs exclusively on the host's built-in Python 3 standard library.
- Normal boot: syncs wizard settings (port/auth/proxy/workspace) and runs
  `hermes gateway run --replace` serving the official Hermes Desktop Webapp.
- First boot (Full .tar.xz/.tar.gz seed or Slim online bootstrap + bundled
  static dist-webapp) or triggered `hermes update`: serves a lightweight
  Hermes-styled live-progress portal on the app port until
  Hermes is ready, then hands off the port cleanly to `hermes gateway run`.
"""

from __future__ import annotations

import collections
import hashlib
from http.cookies import SimpleCookie
import http.server
import json
import lzma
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
import tempfile
import threading
import time
import urllib.parse

APP_DIR = Path(os.environ.get("HERMES_APP_DIR") or Path(__file__).resolve().parent.parent)
SERVER_DIR = Path(__file__).resolve().parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))
import portal_auth
import portal_theme
import offline_seed
import gateway_env
import webapp_dist
import webapp_config
from webapp_dist import _BROWSER_DISPLAY_MARKER, patch_webapp_notranslate, precompress_webapp_dist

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
BOOTSTRAP_PENDING_FILE = VAR_DIR / ".bootstrap-pending"
DEFAULTS_APPLIED_FILE = VAR_DIR / ".fnos_defaults_applied"
PORTAL_ACTIVE_FILE = VAR_DIR / ".portal_active"
RUNTIME_ENV_FILE = VAR_DIR / ".gateway-runtime.env"
SEED_ARCHIVE_XZ = APP_DIR / "seed" / "hermes-seed.tar.xz"
SEED_ARCHIVE_GZ = APP_DIR / "seed" / "hermes-seed.tar.gz"
WEBAPP_DIST_ARCHIVE = APP_DIR / "seed" / "webapp-dist.tar.gz"
PACKAGED_WEBAPP_DIR = VAR_DIR / "packaged-webapp" / "dist-webapp"
INSTALL_SCRIPT = APP_DIR / "scripts" / "install.sh"
WATCHDOG_SCRIPT = APP_DIR / "scripts" / "watchdog.sh"
LOWMEM_PYTHONPATH = APP_DIR / "runtime" / "lowmem"
UV_PIN_VERSION = "0.13.5"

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
        if val and val[0] in ("'", '"'):
            try:
                parts = shlex.split(val, posix=True)
                if len(parts) == 1:
                    val = parts[0]
                elif len(parts) == 0:
                    val = ""
            except ValueError:
                if len(val) >= 2 and val[0] == val[-1]:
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


def build_subprocess_env(settings: dict[str, str], *, renderer: bool = True) -> dict[str, str]:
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
    env["HERMES_APP_DIR"] = str(APP_DIR)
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
    gateway_env.tune_memory(env, LOWMEM_PYTHONPATH)
    # Only advertise a renderer verified against this checkout.
    env.pop("HERMES_WEBAPP_DIST", None)
    active_webapp_dist = resolve_active_webapp_dist() if renderer else None
    if active_webapp_dist is not None:
        env["HERMES_WEBAPP_DIST"] = str(active_webapp_dist)

    lib_dir = APP_DIR / "runtime" / "lib"
    if lib_dir.is_dir():
        existing_ld = env.get("LD_LIBRARY_PATH", "")
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{existing_ld}" if existing_ld else str(lib_dir)

    gateway_env.configure_network(env, settings, resolve_pypi_index(settings))
    return env


def hermes_bin() -> Path:
    return INSTALL_DIR / ".hermes" / "bin" / "hermes"


def renderer_source_hash() -> str | None:
    return webapp_dist.source_hash(INSTALL_DIR, RUNTIME_DIR, APP_DIR / 'runtime/lib')


def resolve_active_webapp_dist() -> Path | None:
    if not hermes_bin().is_file():
        return None
    expected = renderer_source_hash()
    checkout = INSTALL_DIR / 'apps/desktop/dist-webapp'
    if webapp_dist.compatible(PACKAGED_WEBAPP_DIR, expected, published=True):
        return PACKAGED_WEBAPP_DIR
    if webapp_dist.compatible(checkout, expected):
        return checkout
    return None


def publish_available_webapp(emit) -> Path | None:
    active = resolve_active_webapp_dist()
    if active == PACKAGED_WEBAPP_DIR:
        return active
    if active is not None:
        if webapp_dist.stage_renderer(active, PACKAGED_WEBAPP_DIR, renderer_source_hash(), emit):
            return PACKAGED_WEBAPP_DIR
    archive = WEBAPP_DIST_ARCHIVE if WEBAPP_DIST_ARCHIVE.is_file() else find_full_seed_archive()
    if not archive:
        return None
    expected = renderer_source_hash()
    if not expected:
        emit('无法核对当前源码与随包前端，跳过替换。')
        return None
    try:
        if webapp_dist.stage_renderer(archive, PACKAGED_WEBAPP_DIR, expected, emit,
                                     full=archive != WEBAPP_DIST_ARCHIVE):
            return PACKAGED_WEBAPP_DIR
    except (tarfile.TarError, EOFError, lzma.LZMAError) as exc:
        emit(f'随包前端归档无法读取，已保留旧目录：{exc}')
    except OSError as exc:
        raise RuntimeError(f'前端装配失败，已保留旧目录，请检查安装包和磁盘空间。{exc}') from exc
    return None


def ensure_renderer(env, emit) -> Path:
    active = publish_available_webapp(emit)
    if active is None:
        emit('没有与当前源码匹配的预编译前端，正在调用上游构建 Webapp…')
        build_env = dict(env)
        build_env.pop('HERMES_WEBAPP_DIST', None)
        rc = run_logged_cmd([str(hermes_bin()), 'webapp', '--build-only'], build_env, emit, cwd=INSTALL_DIR)
        if rc:
            raise RuntimeError(f'Webapp 构建失败 (exit {rc})，请检查网络和可用内存，或安装匹配的 FPK。')
        checkout = INSTALL_DIR / 'apps/desktop/dist-webapp'
        if not webapp_dist.stage_renderer(checkout, PACKAGED_WEBAPP_DIR, renderer_source_hash(), emit):
            raise RuntimeError('未找到与当前源码匹配的完整 Webapp，请检查构建日志。')
        active = PACKAGED_WEBAPP_DIR
    env['HERMES_WEBAPP_DIST'] = str(active)
    return active


def webapp_dist_ready() -> bool:
    return resolve_active_webapp_dist() is not None


def is_hermes_cli_installed(env: dict[str, str] | None = None) -> bool:
    hb = hermes_bin()
    if not (hb.is_file() and os.access(hb, os.X_OK)):
        return False
    # --version can query remote releases. Only a missing/broken runtime warrants repair.
    try:
        probe_env = env if env is not None else build_subprocess_env(current_settings(), renderer=False)
        result = subprocess.run([str(hb), '--print-runtime-command'], cwd=INSTALL_DIR,
                                env=probe_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=20, check=False)
    except FileNotFoundError:
        return False
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError('本地运行时自检超时或暂不可用，已停止自动修复，请稍后重试。') from exc
    if result.returncode in (126, 127):
        return False
    if result.returncode:
        raise RuntimeError(f'本地运行时自检返回 {result.returncode}，已保留现有环境，请检查日志后重试。')
    facts = HERMES_HOME / 'installs' / offline_seed.install_id(VAR_DIR) / 'facts.json'
    if facts.exists() or (INSTALL_DIR / 'pm/lock.json').is_file():
        python = find_venv_python()
        if python is None or not os.access(python, os.X_OK):
            return False
    return True


def is_hermes_installed(env: dict[str, str] | None = None) -> bool:
    return is_hermes_cli_installed(env) and webapp_dist_ready()


def runtime_repair(env: dict[str, str]) -> str | None:
    """Return 'install' for incomplete runtimes, 'node' for isolated Node loss."""
    if BOOTSTRAP_PENDING_FILE.is_file() or not is_hermes_cli_installed(env):
        return 'install'
    if (INSTALL_DIR / 'scripts/build/freshness.mjs').is_file():
        try:
            binary = webapp_dist.node_binary(RUNTIME_DIR)
        except (FileNotFoundError, KeyError):
            return 'install'  # No tool record to identify a matching Node package.
        except (OSError, TypeError, ValueError) as exc:
            raise webapp_dist.NodeProbeError('无法读取托管 Node 清单，请检查工具链后重试。') from exc
        if not binary.is_file() or not os.access(binary, os.X_OK):
            return 'node'
    return None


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


def ensure_workspace_link(emit) -> None:
    share_paths = os.environ.get("TRIM_DATA_SHARE_PATHS", "")
    first_share = share_paths.split(":", 1)[0].strip() if share_paths else ""
    if not first_share:
        return
    share_dir = Path(first_share)
    try:
        share_dir.mkdir(parents=True, exist_ok=True)
        link = HERMES_HOME / "workspace"
        if link.exists() and not link.is_symlink() and not link.samefile(share_dir):
            emit(f'工作区 {link} 已由本地文件或目录占用，未挂载共享目录。请备份并移走原路径后重启。')
            return
        if not link.exists() or not link.samefile(share_dir):
            with tempfile.TemporaryDirectory(dir=HERMES_HOME) as tmp:
                staged = Path(tmp) / 'workspace'
                staged.symlink_to(share_dir.resolve())
                staged.replace(link)
        if link.samefile(share_dir):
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
    pass_fds: tuple[int, ...] = (),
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
        pass_fds=pass_fds,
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
        if proc.stdout is not None:
            proc.stdout.close()
        with _CHILD_LOCK:
            if _CHILD_PROC is proc:
                _CHILD_PROC = None


def patch_webapp_config(env: dict[str, str], settings: dict[str, str], emit) -> None:
    port = settings['HERMES_PORT']
    first = not DEFAULTS_APPLIED_FILE.is_file()
    pending = VAR_DIR / '.pending_username'
    rename = pending.read_text(encoding='utf-8') if pending.is_file() else ''
    python = find_venv_python()
    if python is None:
        if rename:
            raise RuntimeError('缺少托管 Python，已保留账号修改请求，请修复运行环境。')
        HERMES_HOME.mkdir(parents=True, exist_ok=True)
        webapp_config.initialize_basic(HERMES_HOME / 'config.yaml', int(port))
        return
    cmd = [str(python), str(SERVER_DIR / 'webapp_config.py'), port, '1' if first else '0']
    if rename:
        cmd.append(rename)
    rc = run_logged_cmd(cmd, env, emit, cwd=INSTALL_DIR)
    if rc:
        raise RuntimeError(f'Webapp 配置同步失败 (exit {rc})，已停止写入，请检查 config.yaml。')
    if rename and pending.is_file() and pending.read_text(encoding='utf-8') == rename:
        pending.unlink(missing_ok=True)
        emit('管理员账号已更新，沿用原密码。')
    if first:
        DEFAULTS_APPLIED_FILE.write_text('1\n', encoding='utf-8')
        emit('已应用首次 NAS 默认项，保留已有语言、插件与技能整理设置。')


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


def extract_full_seed(env: dict[str, str], settings: dict[str, str], state: PortalState) -> None:
    archive = find_full_seed_archive()
    if not archive:
        raise RuntimeError('未找到离线种子归档文件')

    def extract(command):
        with offline_seed.stage_lock(Path(command[-1])) as fd:
            rc = run_logged_cmd(command, env, state.emit, pass_fds=(fd,))
        if rc:
            raise RuntimeError(f'解压离线种子失败 (tar exit {rc})')

    def validate():
        webapp_dist.source_hash.cache_clear()
        if not is_hermes_cli_installed(env) or not webapp_dist.compatible(
            INSTALL_DIR / 'apps/desktop/dist-webapp', renderer_source_hash()
        ):
            raise RuntimeError('离线运行时或 Webapp 本地自检失败，请检查安装包。')
        if _SHUTDOWN.is_set():
            raise RuntimeError('应用正在停止，已中止离线安装。')

    offline_seed.deploy(archive, VAR_DIR, state, extract, validate)
    BOOTSTRAP_PENDING_FILE.unlink(missing_ok=True)
    offline_seed.initialize_home(HERMES_HOME, INSTALL_DIR)


def run_offline_repair(env, settings, state) -> None:
    offline_seed.recover(VAR_DIR, state.emit)
    repair = runtime_repair(env)
    if repair == 'install':
        extract_full_seed(env, settings, state)
        return
    if repair == 'node':
        archive = find_full_seed_archive()
        if not archive:
            raise RuntimeError('未找到离线种子归档文件')
        entry = webapp_dist.node_binary(RUNTIME_DIR).parent.parent.name

        def validate():
            webapp_dist.source_hash.cache_clear()
            if not renderer_source_hash() or _SHUTDOWN.is_set():
                raise RuntimeError('托管 Node 修复未完成。')

        offline_seed.repair_node(archive, VAR_DIR, entry, validate, state.emit)
    offline_seed.initialize_home(HERMES_HOME, INSTALL_DIR)


def preserve_stale_install(emit) -> None:
    """Keep fnOS recovery independent of the unmodified upstream installer."""
    if INSTALL_DIR != VAR_DIR / "hermes-agent" or INSTALL_DIR.is_symlink():
        raise RuntimeError("安装目录不在应用数据目录内或为符号链接，请手动检查。")
    if not INSTALL_DIR.exists():
        return
    if not INSTALL_DIR.is_dir() or INSTALL_DIR.is_mount():
        raise RuntimeError("安装路径不是普通目录，请手动检查。")
    # Leave valid checkouts and interrupted Git clones to the upstream repair logic.
    git_dir = INSTALL_DIR / ".git"
    if git_dir.exists() or git_dir.is_symlink():
        return
    backup = VAR_DIR / f"hermes-agent.broken-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    if backup.exists() or backup.is_symlink():
        raise RuntimeError(f"备份路径已存在，未移动安装目录：{backup}")
    INSTALL_DIR.rename(backup)
    emit(f"已将旧的非 Git 安装目录保存在 {backup}，准备重新下载。")


def run_online_bootstrap(env: dict[str, str], settings: dict[str, str], state: PortalState) -> None:
    if not runtime_repair(env):
        state.set_step(3, '核心环境已就绪，仅修复 Webapp 前端…')
        return

    if not shutil.which("git", path=env["PATH"]):
        raise RuntimeError("宿主机未检测到 git 命令，无法拉取上游仓库。请安装 git 或改用 Full 全量离线预装 .fpk。")
    if not shutil.which("curl", path=env["PATH"]):
        raise RuntimeError("宿主机未检测到 curl 命令，无法下载依赖。")

    state.set_step(0, "正在校验内置 uv 并从上游拉取 Hermes Agent 源码...")
    preserve_stale_install(state.emit)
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

    BOOTSTRAP_PENDING_FILE.touch()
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

    BOOTSTRAP_PENDING_FILE.unlink()
    webapp_dist.source_hash.cache_clear()
    state.set_step(3, '正在核对 Webapp 前端与上游版本…')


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
    state.set_step(1, f'正在执行官方 hermes update 原地更新（通道 {channel}）…')
    update_env = dict(env)
    update_env.pop('HERMES_WEBAPP_DIST', None)
    try:
        rc = run_logged_cmd([str(hermes_bin()), 'update', '--yes', '--channel', channel, '--no-gateway-restart'],
                            update_env, state.emit, cwd=INSTALL_DIR)
    finally:
        webapp_dist.source_hash.cache_clear()
    if rc:
        raise RuntimeError(f'hermes update 执行失败 (exit {rc})，请检查日志后重试。')
    # Consume the one-shot request before any fallible renderer work. On
    # restart the checkout and the renderer receipts determine what remains.
    TRIGGER_UPDATE_FILE.unlink(missing_ok=True)
    state.set_step(3, '正在核对更新后的 Webapp 前端…')
    ensure_renderer(env, state.emit)
    state.emit('官方 hermes update 原地更新完成！')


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
        except (OSError, ValueError, AttributeError, TypeError):
            pass
    for cand in (INSTALL_DIR / ".venv" / "bin" / "python", INSTALL_DIR / ".hermes" / "venv" / "bin" / "python"):
        if cand.is_file():
            return cand
    return None


def install_venv_hooks(emit) -> None:
    """The isolated Gateway interpreter ignores PYTHONPATH but reads venv .pth files."""
    venv_py = find_venv_python()
    if venv_py is None:
        return
    venv_root = venv_py.parent.parent
    for sp in venv_root.glob("lib/python*/site-packages"):
        if not sp.is_dir():
            continue
        try:
            hooks = (
                ("_hermes_fnos_native", SERVER_DIR / "portal_native.py", None),
                ("_hermes_fnos_lowmem", LOWMEM_PYTHONPATH / "sitecustomize.py", ""),
                ("_hermes_fnos_theme", SERVER_DIR / "portal_theme.py", "; _hermes_fnos_theme.install_gateway_theme()"),
                ("_hermes_fnos_perf_http", SERVER_DIR / "portal_perf_http.py", None),
                ("_hermes_fnos_perf_models", SERVER_DIR / "portal_perf_models.py", None),
                ("_hermes_fnos_perf_hooks", SERVER_DIR / "portal_perf_hooks.py", None),
                ("_hermes_fnos_perf", SERVER_DIR / "portal_perf.py", "; _hermes_fnos_perf.install_gateway_perf()"),
            )
            for name, source, call in hooks:
                files = [(sp / f"{name}.py", source.read_bytes())]
                if call is not None:
                    files.append((sp / f"{name}.pth", f"import {name}{call}\n".encode()))
                for dest, content in files:
                    if not dest.is_file() or dest.read_bytes() != content:
                        dest.write_bytes(content)
            return
        except OSError as exc:
            emit(f"提示：无法安装 fnOS 运行环境扩展 ({exc})")
            return


def finalize_configuration(env: dict[str, str], settings: dict[str, str], emit) -> None:
    # Each attempt starts with renderer=False. An update can already have
    # verified and published the renderer in this same attempt.
    if env.get('HERMES_WEBAPP_DIST') != str(PACKAGED_WEBAPP_DIR):
        ensure_renderer(env, emit)
    ensure_workspace_link(emit)
    install_venv_hooks(emit)
    patch_webapp_config(env, settings, emit)
    apply_pending_password(env, settings, emit)
    if not has_configured_auth():
        raise RuntimeError("未检测到登录密码配置。请在飞牛「应用中心 → Hermes Agent → 配置」中设置管理员密码后重启。")


STEPS_BY_MODE = {
    "seed": [
        "解压离线预装包",
        "适配本机环境",
        "初始化数据目录",
        "配置工作台登录",
        "启动官方工作台",
    ],
    "bootstrap": [
        "下载源码与工具",
        "安装 Python 依赖",
        "同步技能与插件",
        "配置工作台登录",
        "启动官方工作台",
    ],
    "update": [
        "检查当前实例状态",
        "下载并安装更新",
        "迁移配置与内置技能",
        "同步工作台配置",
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
        self.logs: collections.deque[tuple[int, str]] = collections.deque(maxlen=400)
        self.log_cursor = 0
        self.ready_to_handoff = threading.Event()
        self.retry_event = threading.Event()
        self.skip_update = False
        self.can_skip_update = False

    def emit(self, line: str) -> None:
        clean = strip_ansi(line)
        clean = portal_auth.redact_url_credentials(clean)
        log_line(clean)
        with self.lock:
            self.log_cursor += 1
            self.logs.append((self.log_cursor, f"[{time.strftime('%H:%M:%S')}] {clean}"))

    def set_step(self, index: int, phase: str) -> None:
        with self.lock:
            if index > self.step_index:
                self.step_index = index
            self.phase = phase
        self.emit(f"==> {phase}")

    def set_error(self, err: str) -> None:
        clean_error = portal_auth.redact_url_credentials(strip_ansi(err))
        can_skip = False
        if self.mode == 'update':
            try:
                can_skip = is_hermes_installed()
            except RuntimeError:
                pass
        with self.lock:
            self.can_skip_update = can_skip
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

    def snapshot(self, after_log: int = 0) -> dict:
        settings = current_settings()
        with self.lock:
            first_log = self.logs[0][0] if self.logs else self.log_cursor + 1
            logs_reset = after_log < first_log - 1
            logs = [line for cursor, line in self.logs if logs_reset or cursor > after_log]
            return {
                "mode": self.mode,
                "status": self.status,
                "step_index": self.step_index,
                "steps": self.steps,
                "phase": self.phase,
                "error": self.error,
                "elapsed_sec": int(time.time() - self.started_at),
                "logs": logs,
                "log_cursor": self.log_cursor,
                "logs_reset": logs_reset,
                "proxy_configured": bool(settings["HERMES_PROXY"]),
                "mirror": settings.get("HERMES_MIRROR", "direct"),
                "has_custom_pypi_index": settings.get("HERMES_MIRROR") == "custom" and bool(settings.get("HERMES_PYPI_INDEX", "")),
                "channel": settings["HERMES_CHANNEL"],
                "port": settings["HERMES_PORT"],
                "can_skip_update": self.status == "error" and self.can_skip_update,
                "has_seed": find_full_seed_archive() is not None,
            }


def portal_page(name: str) -> str:
    html = (SERVER_DIR / name).read_text(encoding="utf-8")
    return html.replace("/* fnOS theme */", portal_theme.stylesheet(SERVER_DIR.parent))


PORTAL_HTML = portal_page("progress.html")
PORTAL_LOGIN_HTML = portal_page("login.html")


class ReusableHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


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
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
                try:
                    after_log = max(0, int(query.get("after_log", ["0"])[0]))
                except (TypeError, ValueError, OverflowError):
                    after_log = 0
                self._send_json(200, state.snapshot(after_log=after_log))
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
                cfg["HERMES_PYPI_INDEX"] = resolve_pypi_index(cfg)
                save_env_file(CONFIG_ENV, cfg)
                with state.lock:
                    state.status = "running"
                    state.error = ""
                    state.step_index = 0
                    state.phase = "正在重试..."
                state.retry_event.set()
                self._send_json(200, {"ok": True})
                return
            if parsed.path == "/api/skip-update":
                with state.lock:
                    if not state.can_skip_update or state.status != 'error':
                        self._send_json(409, {'error': '当前环境无法跳过更新'})
                        return
                    TRIGGER_UPDATE_FILE.unlink(missing_ok=True)
                    state.skip_update = True
                    state.status = "running"
                    state.error = ""
                    state.phase = "已跳过更新，准备启动现有版本..."
                state.retry_event.set()
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "not found"})

    return Handler


def run_portal_attempt(state: PortalState) -> None:
    settings = current_settings()
    env = build_subprocess_env(settings, renderer=False)
    if state.mode == 'seed':
        run_offline_repair(env, settings, state)
    elif state.mode == 'bootstrap':
        run_online_bootstrap(env, settings, state)
    elif state.mode == 'update' and not state.skip_update and TRIGGER_UPDATE_FILE.is_file():
        run_upstream_update(env, settings, state)
    state.set_step(3, '正在写入 Webapp 端口、登录鉴权与共享工作区配置...')
    finalize_configuration(env, settings, state.emit)
    write_gateway_runtime_env(env, settings)
    state.set_handing_off()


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
            try:
                run_portal_attempt(state)
                return
            except Exception as exc:
                state.retry_event.clear()
                state.set_error(str(exc))
                while not _SHUTDOWN.is_set() and not state.retry_event.wait(timeout=0.5):
                    pass
                if _SHUTDOWN.is_set():
                    return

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


def wait_for_update_lock_clear() -> None:
    import fcntl
    while not _SHUTDOWN.is_set():
        for name in ('.git/hermes-update.lock', '.hermes-update.lock'):
            try:
                with (INSTALL_DIR / name).open('rb') as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except FileNotFoundError:
                continue
            except BlockingIOError:
                _SHUTDOWN.wait(2)
                break
        else:
            return


def write_gateway_runtime_env(env: dict[str, str], settings: dict[str, str]) -> None:
    gateway_env.publish(env, settings, hermes_bin(), RUNTIME_ENV_FILE)


def main() -> int:
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGHUP, handle_signal)
    wait_for_update_lock_clear()
    if _SHUTDOWN.is_set():
        return 0
    offline_seed.recover(VAR_DIR, log_line)
    settings = current_settings()
    env = build_subprocess_env(settings, renderer=False)
    mode = None
    try:
        if runtime_repair(env):
            mode = 'seed' if find_full_seed_archive() else 'bootstrap'
        elif TRIGGER_UPDATE_FILE.is_file():
            mode = 'update'
        elif not webapp_dist_ready():
            mode = 'bootstrap'
    except webapp_dist.NodeProbeError as exc:
        log_line(str(exc))
        mode = 'bootstrap'
    if mode:
        if not run_portal_task(mode, int(settings['HERMES_PORT'])):
            return 0 if _SHUTDOWN.is_set() else 1
    else:
        finalize_configuration(env, settings, log_line)
        write_gateway_runtime_env(env, settings)
    if _SHUTDOWN.is_set() or {'--prepare', '--sync-only'}.intersection(sys.argv[1:]):
        return 0
    log_line('配置与自检完成，移交至轻量 Shell 守护进程…')
    os.execv('/bin/bash', ['bash', str(WATCHDOG_SCRIPT)])


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, RuntimeError) as exc:
        log_line(portal_auth.redact_url_credentials(str(exc)))
        sys.exit(78)
