"""Remove only the fnOS data sets explicitly selected in wizard/uninstall."""

from contextlib import ExitStack
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys


APP = "com.hermes.agent"
VOLUME = r"/vol[1-9][0-9]*"


def checked_path(raw: str, *, workspace: bool = False) -> Path:
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("未收到有效的飞牛数据目录")
    # Only the fnOS-managed var alias may resolve through a symlink.
    if not workspace and path == Path("/var/apps") / APP / "var":
        path = path.resolve(strict=True)
    suffix = r"/(?:@appshare/)?hermes/workspace" if workspace else "/@appdata/" + re.escape(APP)
    if not re.fullmatch(VOLUME + suffix, str(path)) or path.resolve() != path or path.is_symlink():
        raise ValueError(f"无法确认目录归属，请检查路径和符号链接：{path}")
    return path


def clear_directory(path: Path, fd: int) -> None:
    # Keep the validated directory open throughout cleanup. Never traverse links to
    # shared files, in particular the private home/workspace link.
    root = Path(f"/proc/self/fd/{fd}")
    for entry in root.iterdir():
        if not entry.is_symlink() and entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    # fnOS owns some parent directories. It may leave an empty managed folder.
    if os.access(path.parent, os.W_OK) and os.path.samestat(path.lstat(), os.fstat(fd)):
        path.rmdir()


def uninstall(main_script: str) -> None:
    delete_private = os.getenv("hermes_uninstall_private") == "delete"
    delete_workspace = os.getenv("hermes_uninstall_workspace") == "delete"
    if not (delete_private or delete_workspace):
        return
    if os.getenv("TRIM_APPNAME", APP) != APP or os.getenv("TRIM_APP_STATUS", "UNINSTALL") != "UNINSTALL":
        raise ValueError("当前操作不是卸载 Hermes Agent")
    private = checked_path(os.getenv("TRIM_PKGVAR", ""))
    targets = []
    if delete_workspace:
        first_share = os.getenv("TRIM_DATA_SHARE_PATHS", "").split(":", 1)[0]
        targets.append(checked_path(first_share, workspace=True))
    if delete_private:
        targets.append(private)

    # Preflight every selection before deleting anything. A bind mount can be on
    # the same filesystem, so comparing device numbers alone is insufficient.
    mounts = [line.split()[4] for line in Path("/proc/self/mountinfo").read_text().splitlines()]
    with ExitStack() as stack:
        opened = []
        for path in targets:
            if any(m == str(path) or m.startswith(str(path) + "/") for m in mounts):
                raise ValueError(f"目录包含挂载点，请先解除挂载：{path}")
            try:
                fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            except FileNotFoundError:
                continue
            stack.callback(os.close, fd)
            if Path(f"/proc/self/fd/{fd}").resolve(strict=True) != path:
                raise ValueError(f"目录已变更：{path}")
            opened.append((path, fd))
        # Stop even when a PID file is missing or stale. The lifecycle command
        # also cleans up package-scoped orphan children, and workspace removal
        # must not race with a Gateway that is still writing to that share.
        subprocess.run(["bash", main_script, "stop"], check=True)
        for path, fd in opened:
            clear_directory(path, fd)


if __name__ == "__main__":
    try:
        uninstall(sys.argv[1])
    except (ValueError, OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        message = f"Hermes 数据清理未完成，请检查目录权限和剩余文件。{exc}"
        print(message, file=sys.stderr)
        if os.getenv("TRIM_TEMP_LOGFILE"):
            Path(os.environ["TRIM_TEMP_LOGFILE"]).write_text(message, encoding="utf-8")
        sys.exit(1)
