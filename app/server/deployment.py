"""Common publication helpers for fnOS runtime and renderer files."""
from __future__ import annotations

import os
from pathlib import Path
import stat
import tarfile
import tempfile


def atomic_text(path: Path, text: str) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.is_file() else 0o600
    with tempfile.TemporaryDirectory(dir=path.parent, prefix='.write-') as tmp:
        staged = Path(tmp) / path.name
        staged.write_text(text, encoding='utf-8')
        staged.chmod(mode)
        os.replace(staged, path)


def extract_tar(tf: tarfile.TarFile, dest: Path, *, static: bool = False) -> None:
    """Static bundles contain only files and directories. Full runtimes also need symlinks."""
    root = dest.resolve()
    for member in tf:
        if static and not (member.isfile() or member.isdir()):
            raise RuntimeError(f'静态前端归档包含非普通文件：{member.name}')
        target = (root / member.name).resolve()
        if target != root and root not in target.parents:
            raise RuntimeError(f'归档条目超出解压目录：{member.name}')
        if hasattr(tarfile, 'tar_filter'):
            tf.extract(member, path=dest, filter='tar')
        else:
            tf.extract(member, path=dest)
