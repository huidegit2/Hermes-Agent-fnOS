"""Persist fnOS wizard settings and the matching desktop port as a group."""

from __future__ import annotations

from contextlib import ExitStack, suppress
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
from tempfile import TemporaryDirectory


def file_mode(path: Path) -> int | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"{path} 不是普通文件")
    return stat.S_IMODE(mode)


def stage(
    path: Path, content: str | None, ui: Path, cleanup: ExitStack,
) -> tuple[Path, Path | None, Path | None] | None:
    mode = file_mode(path)
    if mode is None and content is None:
        return None
    if path == ui and mode is None:
        raise ValueError(f"找不到桌面配置 {path}")
    # The desktop file is published last. It needs no rollback link, which
    # the package account may not be allowed to make for a system-owned file.
    directory = Path(cleanup.enter_context(TemporaryDirectory(dir=path.parent, prefix=".hermes-")))
    old = new = None
    if mode is not None and path != ui:
        old = directory / "old"
        os.link(path, old)
    if content is not None:
        new = directory / "new"
        with new.open("x", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), mode if path == ui else 0o600)
            os.fsync(stream.fileno())
    return path, new, old


def commit(changes: dict[Path, str | None], ui: Path, port: str) -> None:
    """Stage every write before publishing any of them. None removes a flag."""
    desktop = desktop_config(ui, port)
    if desktop is not None:
        changes[ui] = desktop  # Always last, after the reversible private changes.
    with ExitStack() as cleanup, ExitStack() as rollback:
        staged = []
        for path, content in changes.items():
            try:
                item = stage(path, content, ui, cleanup)
            except OSError as exc:
                raise OSError(f"无法写入 {path}，{exc}") from exc
            if item is not None:
                staged.append(item)

        # A late rename/unlink failure must not require space to rewrite old data.
        for path, new, old in staged:
            if new is None:
                path.unlink()
            else:
                os.replace(new, path)
            if path == ui:
                continue
            if old is None:
                rollback.callback(path.unlink, missing_ok=True)
            else:
                rollback.callback(os.replace, old, path)
        rollback.pop_all()


def desktop_config(path: Path, port: str) -> str | None:
    if file_mode(path) is None:
        raise ValueError(f"找不到桌面配置 {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entry = data[".url"]["com.hermes.agent.Application"]
        previous = entry["port"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"无法读取桌面配置 {path} 的端口") from exc
    if previous == port:
        return None
    entry["port"] = port
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def saved_value(path: Path, name: str) -> str | None:
    if file_mode(path) is None:
        return None
    # Only parse the requested setting. Never execute fnos.env.
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == name:
            try:
                parts = shlex.split(value, comments=True)
            except ValueError as exc:
                raise ValueError(f"无法读取 fnos.env 中的 {name}") from exc
            if len(parts) != 1:
                raise ValueError(f"fnos.env 中的 {name} 无效")
            return parts[0]
    return None


def saved_port(path: Path) -> str | None:
    port = saved_value(path, "HERMES_PORT")
    if port is not None and not (re.fullmatch(r"[1-9][0-9]{3,4}", port) and 1024 <= int(port) <= 65535):
        raise ValueError("fnos.env 中的 Web 端口无效")
    return port


def apply(action: str, app_dir: str, var_dir: str, *settings: str) -> None:
    private = Path(var_dir)
    config = private / "fnos.env"
    ui = Path(app_dir) / "ui/config"
    changes: dict[Path, str | None] = {}
    if action == "upgrade":
        port = saved_port(config)
        if port is None:
            return
    else:
        port, user, proxy, channel, mirror, pypi = settings
        user = user.strip()
        rename = action == 'config' and bool(user)
        if action == 'config' and not user:
            user = saved_value(config, 'HERMES_USERNAME') or 'admin'
        if not user or len(user.splitlines()) != 1:
            raise ValueError('请输入有效的单行管理员账号')
        values = {
            "HERMES_CHANNEL": channel, "HERMES_MIRROR": mirror,
            "HERMES_PYPI_INDEX": pypi.strip(), "HERMES_PORT": port,
            "HERMES_PROXY": proxy.strip(), "HERMES_USERNAME": user,
        }
        changes[config] = "".join(f"{key}={shlex.quote(value)}\n" for key, value in values.items())
        password = os.getenv("hermes_password", "")
        pending = private / '.pending_password'
        if password:
            changes[pending] = password + "\n"
            changes[private / '.pending_username'] = None
        elif rename and file_mode(pending) is None:
            changes[private / '.pending_username'] = user
        if action == "config":
            update = os.getenv("hermes_trigger_update") in ("true", "TRUE", "1", "yes", "YES")
            changes[private / ".trigger_update"] = "" if update else None

    commit(changes, ui, port)


if __name__ == "__main__":
    try:
        apply(*sys.argv[1:])
    except (OSError, ValueError) as exc:
        message = f"Hermes 配置保存失败，请检查文件权限和剩余空间。{exc}"
        print(message, file=sys.stderr)
        if os.getenv("TRIM_TEMP_LOGFILE"):
            with suppress(OSError):
                Path(os.environ["TRIM_TEMP_LOGFILE"]).write_text(message, encoding="utf-8")
        sys.exit(1)
