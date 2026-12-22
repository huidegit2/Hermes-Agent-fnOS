#!/usr/bin/env python3
"""Sync Hermes-Agent-fnOS packaging metadata & upstream assets with NousResearch/hermes-agent.

Checks the latest official stable release of NousResearch/hermes-agent (or --tag),
updates:
  - manifest (version)
  - app/scripts/install.sh (BOM-free LF)
  - assets/desktop-icon-dark.png & assets/icon-master.svg & UPSTREAM_LICENSE
  - ICON.PNG, ICON_256.PNG, app/ui/images/icon_{64,256}.png
  - uv version & SHA256 pins in build.sh and app/server/supervisor.py (from upstream pm/lock.json)
  - CHANGELOG.md entry

Outputs `changed`, `version`, `tag`, `prev_version` to $GITHUB_OUTPUT when present.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_REPO = "NousResearch/hermes-agent"
SEMVER_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
LOCAL_VER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?$")


def http_get(url: str) -> bytes:
    headers = {"User-Agent": "Hermes-Agent-fnOS-Sync/1.0"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and "api.github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github+json"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def read_local_version() -> str:
    for line in (ROOT / "manifest").read_text(encoding="utf-8").splitlines():
        if line.split("=", 1)[0].strip() == "version":
            return line.split("=", 1)[1].strip()
    raise RuntimeError("Could not read version from manifest")


def parse_version_tuple(ver: str) -> tuple[int, int, int]:
    """Return the upstream 3-part base version tuple (ignoring optional 4th fnOS revision digit)."""
    m = LOCAL_VER_RE.fullmatch(ver.strip())
    if not m:
        raise ValueError(f"Unsupported version format: {ver}")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def validate_version(ver: str) -> str:
    match = SEMVER_RE.fullmatch(ver.strip())
    if not match:
        raise ValueError(f"Unsupported version format: {ver}")
    return match.group(1)


def fetch_latest_tag() -> str:
    try:
        data = json.loads(http_get(f"https://api.github.com/repos/{UPSTREAM_REPO}/releases/latest").decode("utf-8"))
        tag = str(data.get("tag_name") or "").strip()
        if SEMVER_RE.fullmatch(tag):
            return tag
    except Exception:
        pass
    releases = json.loads(http_get(f"https://api.github.com/repos/{UPSTREAM_REPO}/releases?per_page=20").decode("utf-8"))
    for rel in releases:
        if rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name") or "").strip()
        if SEMVER_RE.fullmatch(tag):
            return tag
    raise RuntimeError("Could not find a stable SemVer release from upstream")


def download_raw(tag: str, repo_path: str) -> bytes:
    url = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}/{tag}/{repo_path}"
    return http_get(url)


def write_lf_bytes(dest: Path, data: bytes) -> None:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    data = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)


def update_manifest_version(new_ver: str) -> None:
    p = ROOT / "manifest"
    lines = []
    for line in p.read_text(encoding="utf-8").splitlines(keepends=True):
        if line.split("=", 1)[0].strip() == "version":
            line = f"version               = {new_ver}\n"
        lines.append(line)
    p.write_text("".join(lines), encoding="utf-8", newline="\n")


def sync_uv_pins(lock_data: dict) -> str:
    uv_pkg = lock_data.get("packages", {}).get("uv", {})
    uv_ver = str(uv_pkg.get("version") or "").strip()
    arts = uv_pkg.get("artifacts", {})
    x64_sha = str((arts.get("linux-x64") or {}).get("sha256") or "").strip()
    arm_sha = str((arts.get("linux-arm64") or {}).get("sha256") or "").strip()
    if not (uv_ver and len(x64_sha) == 64 and len(arm_sha) == 64):
        print("Warning: could not parse uv pins from upstream pm/lock.json; keeping existing pins.")
        return ""

    build_sh = ROOT / "build.sh"
    text = build_sh.read_text(encoding="utf-8")
    text = re.sub(r'UV_VERSION="\$\{UV_VERSION:-[^"]+\}"', f'UV_VERSION="${{UV_VERSION:-{uv_ver}}}"', text)
    text = re.sub(
        r'(UV_ARCH=x86_64-unknown-linux-gnu\n\s+UV_SHA256=")[^"]+(")',
        rf"\g<1>{x64_sha}\2",
        text,
    )
    text = re.sub(
        r'(UV_ARCH=aarch64-unknown-linux-gnu\n\s+UV_SHA256=")[^"]+(")',
        rf"\g<1>{arm_sha}\2",
        text,
    )
    build_sh.write_text(text, encoding="utf-8", newline="\n")

    sup_py = ROOT / "app" / "server" / "supervisor.py"
    sup_text = sup_py.read_text(encoding="utf-8")
    sup_text = re.sub(r'UV_PIN_VERSION = "[^"]+"', f'UV_PIN_VERSION = "{uv_ver}"', sup_text)
    sup_py.write_text(sup_text, encoding="utf-8", newline="\n")

    build_seed = ROOT / "scripts" / "build_seed.sh"
    if build_seed.is_file():
        seed_text = build_seed.read_text(encoding="utf-8")
        seed_text = re.sub(r'UV_VERSION="\$\{UV_VERSION:-[^"]+\}"', f'UV_VERSION="${{UV_VERSION:-{uv_ver}}}"', seed_text)
        build_seed.write_text(seed_text, encoding="utf-8", newline="\n")

    print(f"Synced uv pin -> {uv_ver} (x64={x64_sha[:12]}, arm64={arm_sha[:12]})")
    return uv_ver


def update_changelog(new_ver: str, tag: str) -> None:
    cl = ROOT / "CHANGELOG.md"
    header = f"## [{new_ver}]"
    if cl.is_file() and header in cl.read_text(encoding="utf-8"):
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    entry = (
        f"## [{new_ver}] - {today}\n\n"
        f"- 自动同步上游 [NousResearch/hermes-agent {tag}](https://github.com/{UPSTREAM_REPO}/releases/tag/{tag})\n"
        f"- 同步上游官方 `install.sh`、图标资源与 `pm/lock.json` 中的 `uv` 版本校验值\n"
        f"- 自动预编译跨平台静态 Webapp 前端与 `x86_64` 离线种子并发布双架构 `.fpk`\n\n"
    )
    if cl.is_file():
        existing = cl.read_text(encoding="utf-8")
        marker = "\n## ["
        idx = existing.find(marker)
        if idx != -1:
            updated = existing[: idx + 1] + entry + existing[idx + 1 :]
        else:
            updated = existing.rstrip() + "\n\n" + entry
        cl.write_text(updated, encoding="utf-8", newline="\n")
    else:
        cl.write_text("# 更新日志 (CHANGELOG)\n\n" + entry, encoding="utf-8", newline="\n")


def write_github_output(values: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8") as fh:
        for k, v in values.items():
            fh.write(f"{k}={v}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default="", help="Explicit upstream tag to sync (e.g. v1.0.6)")
    parser.add_argument("--force", action="store_true", help="Sync even if version matches local manifest")
    parser.add_argument("--check-only", action="store_true", help="Check upstream version without modifying files")
    parser.add_argument("--skip-existing-tag", action="store_true", help="Skip versions already tagged in a full checkout")
    args = parser.parse_args()

    local_ver = read_local_version()
    upstream_ver = validate_version(args.tag.strip() or fetch_latest_tag())
    tag = f"v{upstream_ver}"

    print(f"Local version:    {local_ver}")
    print(f"Upstream release: {tag} ({upstream_ver})")

    newer = parse_version_tuple(upstream_ver) > parse_version_tuple(local_ver)
    if parse_version_tuple(upstream_ver) < parse_version_tuple(local_ver) and not args.force:
        raise RuntimeError(f"Refusing to downgrade local version {local_ver} to {upstream_ver}")
    should_sync = args.force or newer or bool(args.tag.strip())

    if should_sync and args.skip_existing_tag and not args.check_only:
        # Scheduled runs fetch all tags, including historical versions no longer on main.
        ref = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/tags/{tag}"], cwd=ROOT)
        if ref.returncode not in (0, 1):
            ref.check_returncode()
        if ref.returncode == 0:
            print(f"::warning::Skipped {tag}: this package tag already exists. Keeping main at v{local_ver}. "
                  "No release created or replaced. Check the tag and release before publishing manually.")
            should_sync = False

    if args.check_only or not should_sync:
        print("No sync performed." if not should_sync else "Check-only mode: update available.")
        write_github_output({
            "changed": "false",
            "version": local_ver,
            "tag": f"v{local_ver}",
            "prev_version": local_ver,
            "update_available": "true" if newer else "false",
        })
        return 0

    print(f"Syncing upstream {tag}...")
    install_sh = download_raw(tag, "scripts/install.sh")
    write_lf_bytes(ROOT / "app" / "scripts" / "install.sh", install_sh)
    os.chmod(ROOT / "app" / "scripts" / "install.sh", 0o755)

    for repo_path, dest in (
        ("apps/desktop/assets/icon-dark.png", ROOT / "assets" / "desktop-icon-dark.png"),
        ("assets/icon-master.svg", ROOT / "assets" / "icon-master.svg"),
        ("LICENSE", ROOT / "UPSTREAM_LICENSE"),
    ):
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(download_raw(tag, repo_path))
        except Exception as exc:
            print(f"Warning: could not fetch {repo_path}: {exc}")

    lock_data = json.loads(download_raw(tag, "pm/lock.json").decode("utf-8-sig"))
    sync_uv_pins(lock_data)

    # Regenerate fnOS PNG icons from updated official artwork
    subprocess.run([sys.executable, str(ROOT / "scripts" / "generate_icons.py")], check=True)
    update_manifest_version(upstream_ver)
    update_changelog(upstream_ver, tag)

    write_github_output({
        "changed": "true",
        "version": upstream_ver,
        "tag": f"v{upstream_ver}",
        "prev_version": local_ver,
        "update_available": "true",
    })
    print(f"✓ Synced to upstream {tag} successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
