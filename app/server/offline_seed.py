"""Stage a Full runtime separately. Never extract into an existing Hermes home."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tarfile
import tempfile

from deployment import atomic_text, extract_tar


def install_id(var: Path) -> str:
    return hashlib.sha256(str(var.resolve() / "hermes-agent").encode()).hexdigest()[:16]


def _fix_uv_aliases(root: Path, old_prefix: str) -> int:
    """Relativize uv's top-level minor-version links, including older Full installs."""
    uv = root / 'home/tools/uv-python'
    if not uv.is_dir() or uv.resolve() != root.resolve() / 'home/tools/uv-python' or not old_prefix:
        return 0
    original = Path(old_prefix) / 'home/tools/uv-python'
    fixed = 0
    for link in uv.iterdir():
        if not link.name.startswith('cpython-') or not link.is_symlink():
            continue
        target = Path(os.readlink(link))
        if target.parent != original or not target.name.startswith('cpython-'):
            continue
        local = uv / target.name
        if not local.is_dir() or local.is_symlink():
            raise RuntimeError(f'离线包缺少 uv Python 目录：{local.name}')
        with tempfile.TemporaryDirectory(dir=uv, prefix='.uv-link-') as tmp:
            replacement = Path(tmp) / link.name
            replacement.symlink_to(target.name)
            replacement.replace(link)
        fixed += 1
    return fixed


def _repair_installed_aliases(var: Path, emit) -> None:
    # An existing installation can be upgraded without ever unpacking another seed.
    try:
        meta = json.loads((var / '.seed-meta.json').read_text(encoding='utf-8'))
        if _fix_uv_aliases(var, meta['build_var_dir']):
            emit('已修复旧版离线环境的 uv Python 链接。')
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        emit(f'提示：未能修复旧版 uv Python 链接，已保留现有环境。{exc}')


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
    patched_links = _fix_uv_aliases(stage, old_prefix)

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


_JOURNAL = '.seed-promotion.json'
_STAGING = '.seed-staging.json'


def _exists(path: Path) -> bool:
    return path.exists() or path.is_symlink()


@contextmanager
def _promotion_lock(var: Path):
    with (var / '.seed-promotion.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _rollback(var: Path, stage: Path, backup: Path, paths: list[str]) -> None:
    for relative in reversed(paths):
        source, target, old = stage / relative, var / relative, backup / relative
        # Source existed when the journal was written. Its absence means the
        # new entry reached the live path, even if interrupted just after rename.
        if not _exists(source):
            target.rename(source)
        if _exists(old):
            if _exists(target):
                raise RuntimeError(f'无法恢复离线安装备份，目标已存在：{target}')
            old.rename(target)
    (var / _JOURNAL).unlink()
    shutil.rmtree(backup, ignore_errors=True)


@contextmanager
def stage_lock(stage: Path):
    # The external tar inherits this lock. A killed supervisor can leave tar alive.
    fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _discard_stage(var: Path) -> None:
    record = var / _STAGING
    try:
        info = json.loads(record.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return
    stage = var / info['stage']
    if stage.parent != var or not stage.name.startswith('.seed-stage-') or stage.is_symlink():
        raise RuntimeError('无法确认解压暂存目录，已保留原文件。')
    if stage.exists():
        with stage_lock(stage) as fd:
            if os.fstat(fd).st_ino != info['inode']:
                raise RuntimeError('解压暂存目录已更换，已保留原文件。')
            shutil.rmtree(stage)
    record.unlink()


def _recover_locked(var: Path, emit) -> None:
    # The promotion journal takes precedence. Its rollback still needs the stage.
    if (var / _JOURNAL).exists():
        plan = json.loads((var / _JOURNAL).read_text(encoding='utf-8'))
        stage, backup = var / plan['stage'], var / plan['backup']
        if (stage.parent != var or not stage.is_dir() or stage.is_symlink()
                or backup.parent != var or not backup.name.startswith('hermes-runtime.backup-')
                or not backup.is_dir() or backup.is_symlink()):
            raise RuntimeError('离线安装恢复目录无效，请检查应用数据目录。')
        for relative in plan['paths']:
            path = Path(relative)
            if path.is_absolute() or not path.parts or '..' in path.parts:
                raise RuntimeError('离线安装恢复路径无效。')
        _rollback(var, stage, backup, plan['paths'])
        if not (var / _STAGING).exists() and stage.name.startswith('.seed-stage-'):
            shutil.rmtree(stage, ignore_errors=True)  # Pre-staging-journal releases.
        emit('已恢复中断的离线安装。')
    if (var / _STAGING).exists():
        _discard_stage(var)
        emit('已清理中断的离线解压目录。')


def recover(var: Path, emit) -> None:
    with _promotion_lock(var):
        _recover_locked(var, emit)
        _repair_installed_aliases(var, emit)


@contextmanager
def _staging(var: Path, emit):
    with _promotion_lock(var):
        _recover_locked(var, emit)
        stage = Path(tempfile.mkdtemp(dir=var, prefix='.seed-stage-'))
        try:
            atomic_text(var / _STAGING, json.dumps({'stage': stage.name, 'inode': stage.stat().st_ino}))
        except BaseException:
            stage.rmdir()
            raise
        try:
            yield stage
        finally:
            if not (var / _JOURNAL).exists():
                _discard_stage(var)


def _promote(stage: Path, var: Path, validate, emit) -> None:
    with _promotion_lock(var):
        if (var / _JOURNAL).exists():
            raise RuntimeError('请先恢复中断的离线安装。')
        _promote_locked(stage, var, validate, emit)


def _promote_locked(stage: Path, var: Path, validate, emit) -> None:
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
    _switch_locked(stage, var, paths, validate, emit)


def _switch_locked(stage: Path, var: Path, paths: list[str], validate, emit) -> None:
    if stage.parent != var:
        raise RuntimeError('离线安装暂存目录必须位于应用数据目录内。')
    for relative in paths:
        source, target = stage / relative, var / relative
        if not _exists(source):
            raise RuntimeError(f'离线包缺少 {relative}')
        if target.is_symlink() or target.parent.resolve() != var.resolve() / Path(relative).parent:
            raise RuntimeError(f'运行时目录指向其他位置，已中止替换：{target}')
        target.parent.mkdir(parents=True, exist_ok=True)

    backup = Path(tempfile.mkdtemp(prefix='hermes-runtime.backup-', dir=var))
    journal = var / _JOURNAL
    atomic_text(journal, json.dumps({'stage': stage.name, 'backup': backup.name, 'paths': paths}))
    saved = False
    try:
        for relative in paths:
            source, target = stage / relative, var / relative
            if target.exists():
                old = backup / relative
                old.parent.mkdir(parents=True, exist_ok=True)
                target.rename(old)
                saved = True
            source.rename(target)
        validate()
    except BaseException:
        _rollback(var, stage, backup, paths)
        raise
    journal.unlink()
    if saved:
        emit(f'原运行环境备份目录：{backup}')
    else:
        backup.rmdir()


def repair_node(archive: Path, var: Path, entry: str, validate, emit) -> None:
    """Restore only a matching Node package. Never downgrade a healthy checkout."""
    if not re.fullmatch(r'node-[\w.+-]+', entry):
        raise RuntimeError('无法识别托管 Node 目录，请检查工具清单。')
    relative = 'home/tools/' + entry
    emit(f'正在从离线种子恢复 {entry}，保留现有 Hermes 源码及 Python 环境…')
    with _staging(var, emit) as stage:
        with tarfile.open(archive, 'r|*', bufsize=64 * 1024) as tf:
            for item in tf:
                tf.members.clear()
                name = item.name.removeprefix('./')
                if name == relative or name.startswith(relative + '/'):
                    if '..' in Path(name).parts or not (item.isdir() or item.isfile() or item.issym()):
                        raise RuntimeError('离线包内 Node 目录格式无效。')
                    if item.issym():
                        target = (stage / name).parent / item.linkname
                        if (stage / relative).resolve() not in target.resolve().parents:
                            raise RuntimeError('离线包内 Node 链接指向工具目录之外。')
                    tf.extract(item, stage, **({'filter': 'data'} if hasattr(tarfile, 'data_filter') else {}))
        binary = stage / relative / 'bin/node'
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise RuntimeError(f'离线包缺少匹配的 {entry}，请使用与当前源码匹配的 Full 包。')
        _switch_locked(stage, var, [relative], validate, emit)


def deploy(archive: Path, var: Path, state, extract, validate) -> None:
    state.set_step(0, f'正在解压离线预装包 ({archive.name})，无需联网...')
    with _staging(var, state.emit) as stage:
        if archive.name.endswith('.xz') and shutil.which('tar') and shutil.which('xz'):
            extract(['tar', '-xJf', str(archive), '-C', str(stage)])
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
        _promote_locked(stage, var, validate, state.emit)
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
