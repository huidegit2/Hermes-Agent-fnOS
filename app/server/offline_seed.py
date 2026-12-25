"""Stage a Full runtime separately. Never extract into an existing Hermes home."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

from deployment import extract_tar


def install_id(var: Path) -> str:
    return hashlib.sha256(str(var.resolve() / "hermes-agent").encode()).hexdigest()[:16]


def relocate_seed_paths(old_prefix: str, new_prefix: str, emit, old_install_id: str = "", *, stage: Path) -> None:
    """Rewrite absolute build-time prefix & pm install_id in extracted wrappers, symlinks, and metadata."""
    new_prefix = str(Path(new_prefix).resolve())
    new_install_id = install_id(Path(new_prefix))
    install = stage / "hermes-agent"
    if not old_prefix or (old_prefix == new_prefix and (not old_install_id or old_install_id == new_install_id)):
        return
    emit(f"正在适配本机安装路径 ({new_prefix}, install_id={new_install_id})...")

    installs_root = stage / "home/installs"
    if old_install_id and old_install_id != new_install_id and (installs_root / old_install_id).is_dir():
        dst_install = installs_root / new_install_id
        if dst_install.exists():
            raise RuntimeError("离线包中存在冲突的安装目录")
        (installs_root / old_install_id).rename(dst_install)

    replacements: list[tuple[str, str]] = [(old_prefix, new_prefix)]
    if old_install_id and old_install_id != new_install_id:
        replacements.append((old_install_id, new_install_id))
    byte_repls = [(a.encode("utf-8"), b.encode("utf-8")) for a, b in replacements]

    roots = [
        stage / "home/installs",
        install / ".hermes",
        install / ".venv",
        stage / "userhome/.local/bin",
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
                except OSError as exc:
                    raise RuntimeError(f"无法重定位 {p}") from exc

    for rel_file in (
        install / ".hermes-bootstrap-complete",
        install / "install-stamp.json",
        stage / "home/tools/facts.json",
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
            except OSError as exc:
                raise RuntimeError(f"无法重定位 {rel_file}") from exc

    emit(f"路径适配完成（已修正 {patched_files} 个文件、{patched_links} 个符号链接）")


def _promote(stage: Path, var: Path, validate, emit) -> None:
    # Only replace the runtime for this checkout. Repair must not reintroduce
    # deleted skills or replace any of the user's defaults.
    home = var / 'home'
    fresh = not (var / 'hermes-agent').exists() and not any(p.name != 'tools' for p in home.iterdir())
    paths = ['hermes-agent', '.seed-meta.json']
    for group in ('home/tools', 'userhome/.local/bin'):
        paths.extend(str(p.relative_to(stage)) for p in (stage / group).iterdir())
    install = 'home/installs/' + install_id(var)
    # Repair the pm installation while keeping local package preferences.
    declined = var / install / 'declined-packages.json'
    if declined.is_file():
        shutil.copy2(declined, stage / install / declined.name)
    paths.append(install)
    if fresh:
        paths.extend('home/' + name for name in ('skills', 'plugins', 'runtime', 'SOUL.md')
                     if (stage / 'home' / name).exists())
    # Keep the previous runtime outside the disposable staging directory even
    # if rollback is interrupted. Renames on this volume do not copy gigabytes.
    backup = Path(tempfile.mkdtemp(prefix='hermes-runtime.backup-', dir=var))
    saved = False
    committed = False
    try:
        with ExitStack() as rollback:
            for relative in paths:
                source, target = stage / relative, var / relative
                if target.is_symlink() or target.parent.resolve() != var.resolve() / Path(relative).parent:
                    raise RuntimeError(f'运行时目录指向其他位置，已中止替换：{target}')
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    old = backup / relative
                    old.parent.mkdir(parents=True, exist_ok=True)
                    target.rename(old)
                    rollback.callback(old.rename, target)
                    saved = True
                source.rename(target)
                rollback.callback(target.rename, source)
            validate()
            rollback.pop_all()
            committed = True
    finally:
        if saved and committed:
            emit(f'原运行环境备份目录：{backup}')
        elif not saved:
            backup.rmdir()
        else:
            emit(f'运行环境切换失败，已尝试回滚，请检查备份目录：{backup}')


def deploy(archive: Path, var: Path, state, extract, validate) -> None:
    state.set_step(0, f'正在解压离线预装包 ({archive.name})，无需联网...')
    with tempfile.TemporaryDirectory(dir=var, prefix='.seed-stage-') as temp:
        stage = Path(temp)
        if archive.name.endswith('.xz') and shutil.which('tar') and shutil.which('xz'):
            extract(['tar', '-xJf', str(archive), '-C', temp])
        else:
            with tarfile.open(archive, 'r:*') as tf:
                extract_tar(tf, stage)
        state.set_step(1, '正在适配本机数据目录与虚拟环境路径...')
        meta = json.loads((stage / '.seed-meta.json').read_text(encoding='utf-8'))
        old_id = meta['build_install_id']
        if not re.fullmatch('[0-9a-f]{16}', old_id) or not meta['build_var_dir']:
            raise RuntimeError('离线包缺少有效的安装路径信息')
        relocate_seed_paths(meta['build_var_dir'], str(var), state.emit, old_id, stage=stage)
        for name in ('hermes-agent/.hermes/bin/hermes', 'hermes-agent/apps/desktop/dist-webapp/index.html',
                     f'home/installs/{install_id(var)}/facts.json'):
            if not (stage / name).is_file():
                raise RuntimeError(f'离线包缺少 {name}')
        state.set_step(2, '正在切换运行环境，保留现有用户数据...')
        _promote(stage, var, validate, state.emit)
    state.emit('离线预装环境部署并自检通过！')


def initialize_home(home: Path, install: Path) -> None:
    for sub in ('cron', 'sessions', 'logs', 'pairing', 'hooks', 'image_cache', 'audio_cache', 'memories', 'skills'):
        (home / sub).mkdir(parents=True, exist_ok=True)
    for name, template in (('.env', '.env.example'), ('config.yaml', 'cli-config.yaml.example')):
        target = home / name
        source = install / template
        if target.exists() or target.is_symlink():
            continue
        if source.is_file() or name == '.env':
            with target.open('xb') as stream:
                os.fchmod(stream.fileno(), 0o600)
                if source.is_file():
                    stream.write(source.read_bytes())
