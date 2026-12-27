"""Check the Full runtime before packaging, without unpacking it on disk."""
import json
import lzma
from pathlib import Path
import re
import sys
import tarfile


def architecture(value):
    if value in ('x86_64', 'amd64'):
        return 'x86_64'
    if value in ('aarch64', 'arm64'):
        return 'arm64'
    raise ValueError(f'Unsupported seed architecture: {value}')


def validate(path: Path, version: str, arch: str) -> None:
    required = {
        'hermes-agent/.hermes/bin/hermes', 'home/tools/facts.json',
        'hermes-agent/apps/desktop/dist-webapp/index.html',
        'hermes-agent/apps/desktop/dist-webapp/hermes-build.json',
    }
    files = set()
    has_bin = False
    meta = None
    # tarfile normally keeps every header, including the entire Python environment.
    compression = 'xz' if path.name.endswith('.xz') else 'gz'
    with tarfile.open(path, 'r|' + compression, bufsize=1024 * 1024) as archive:
        for member in archive:
            archive.members.clear()
            name = member.name.removeprefix('./')
            if name == '.seed-meta.json':
                if meta is not None or not member.isfile() or not 0 < member.size <= 65536:
                    raise ValueError('Invalid or duplicate .seed-meta.json')
                meta = json.load(archive.extractfile(member))
                if not isinstance(meta, dict) or meta.get('schema') != 1:
                    raise ValueError('Invalid seed metadata schema')
                if meta.get('version') != version:
                    raise ValueError(f"Seed version {meta.get('version')} does not match {version}")
                if architecture(meta.get('arch')) != architecture(arch):
                    raise ValueError(f"Seed architecture {meta['arch']} does not match {arch}")
                if (not isinstance(meta.get('build_install_id'), str)
                        or not re.fullmatch('[0-9a-f]{16}', meta['build_install_id'])
                        or not isinstance(meta.get('build_var_dir'), str)
                        or not Path(meta['build_var_dir']).is_absolute() or meta['build_var_dir'] == '/'):
                    raise ValueError('Missing seed relocation metadata')
            if (name == 'userhome/.local/bin' and member.isdir()) or name.startswith('userhome/.local/bin/'):
                has_bin = True
            if name == 'hermes-agent/.hermes/bin/hermes' and not member.mode & 0o111:
                raise ValueError('Seed launcher is not executable')
            if member.isfile() and member.size and (name in required or (
                    name.startswith('home/installs/') and name.endswith('/facts.json'))):
                files.add(name)
    if meta is None:
        raise ValueError('Missing .seed-meta.json')
    if not has_bin:
        raise ValueError('Missing userhome/.local/bin')
    required.add(f"home/installs/{meta['build_install_id']}/facts.json")
    if required - files:
        raise ValueError(f"Missing or empty seed files: {', '.join(sorted(required - files))}")


if __name__ == '__main__':
    try:
        validate(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
    except (OSError, EOFError, tarfile.TarError, lzma.LZMAError, ValueError) as exc:
        raise SystemExit(f'Full seed validation failed: {exc}') from exc
