#!/usr/bin/env python3
"""Resume a failed release or FnDepot registration before the next scheduled sync."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

if __package__:
    from . import sync_upstream, update_fnpack
else:
    import sync_upstream
    import update_fnpack

ROOT = Path(__file__).resolve().parent.parent
APP = update_fnpack.APP_KEY
SLIM = (f"{APP}-slim-x86_64.fpk", f"{APP}-slim-arm64.fpk")
SUMS = "SHA256SUMS.txt"
REQUIRED = (*SLIM, f"{APP}-full-x86_64.fpk", SUMS)


def output(*args: str) -> str:
    return subprocess.check_output(args, cwd=ROOT, encoding="utf-8").strip()


def pushed_commit(version: str) -> str | None:
    """Resolve lightweight and annotated tags, checking the remote, not just local refs."""
    ref = f"refs/tags/v{version}"
    remote = output("git", "ls-remote", "origin", "refs/heads/main", ref, ref + "^{}")
    refs = {name: sha for sha, name in (line.split() for line in remote.splitlines())}
    if refs.get("refs/heads/main") != output("git", "rev-parse", "HEAD"):
        raise RuntimeError("main changed since checkout. Retry with the current main commit.")
    if ref not in refs:
        print(f"::warning::main declares v{version}, but {ref} is missing on origin. "
              "If a sync push was interrupted, verify the intended release commit and restore its tag before retrying.")
        return None
    commit = refs.get(ref + "^{}", refs[ref])
    ancestor = subprocess.run(["git", "merge-base", "--is-ancestor", commit, "HEAD"], cwd=ROOT)
    if ancestor.returncode == 1:
        print(f"::warning::Ignoring v{version} outside main history.")
        return None
    ancestor.check_returncode()
    manifest = output("git", "show", f"{commit}:manifest")
    if re.findall(r"^version[ \t]*=[ \t]*(\S+)[ \t]*$", manifest, re.MULTILINE) != [version]:
        print(f"::warning::Ignoring v{version} with a mismatched tagged manifest.")
        return None
    return commit


def restore_index(version: str, assets: dict, published_at: str) -> None:
    """Use only the published Slim packages and check both against the published sums."""
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        cmd = ["gh", "release", "download", f"v{version}", "--dir", tmp]
        for name in (*SLIM, SUMS):
            cmd.extend(["--pattern", name])
        subprocess.run(cmd, cwd=ROOT, check=True)
        sums = (directory / SUMS).read_text(encoding="utf-8").splitlines()
        for name in (*SLIM, SUMS):
            path = directory / name
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            asset = assets[name]
            if path.stat().st_size != asset["size"] or asset.get("digest") not in (None, f"sha256:{digest}"):
                raise ValueError(f"Release metadata does not match {name}")
            if name in SLIM and [s for s in sums if s.endswith(f"  {name}")] != [f"{digest}  {name}"]:
                raise ValueError(f"Missing or invalid SHA-256 for {name}")

        index = ROOT / "fnpack.json"
        update_fnpack.update_release(index, version, directory, root=ROOT, updated_at=published_at)
        errors = update_fnpack.validate_fnpack_file(index, root=ROOT)
        if errors:
            raise ValueError("\n".join(errors))


def reconcile() -> dict[str, str]:
    version = sync_upstream.read_local_version()
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9]+)?", version):
        raise ValueError(f"Invalid fnOS version: {version}")
    tag = f"v{version}"
    commit = pushed_commit(version)
    if not commit:
        return {}

    runs = json.loads(output("gh", "run", "list", "--workflow", "release.yml", "--limit", "100",
                             "--json", "status,headSha,headBranch"))
    if any(run["status"] != "completed" and (run["headSha"] == commit or run["headBranch"] in (tag, "main"))
           for run in runs):
        print(f"Release workflow active for {tag} or main. Deferring this sync.")
        return {"action": "defer"}

    # The by-tag endpoint omits drafts. A failed lookup must never mean 'create a release'.
    pages = json.loads(output("gh", "api", "--paginate", "--slurp", "repos/{owner}/{repo}/releases?per_page=100"))
    matches = [release for page in pages for release in page if release["tag_name"] == tag]
    index = json.loads((ROOT / "fnpack.json").read_text(encoding="utf-8"))
    registered = version in index["apps"][APP]["releases"]
    if not matches:
        if registered:
            print(f"::warning::{tag} is indexed but its release is missing. Preserve the registered hashes for manual review.")
            return {}
        print(f"Retrying the missing {tag} release at {commit}.")
        return {"action": "rebuild", "version": version, "ref": commit}

    release = matches[0]
    if len(matches) != 1 or release["draft"] or release["prerelease"] or not release["published_at"]:
        print(f"::warning::{tag} has no unambiguous stable release. Leaving it untouched.")
        return {}
    assets = {a["name"]: a for a in release["assets"] if a["state"] == "uploaded" and a["size"] > 0}
    if not all(name in assets for name in REQUIRED):
        print(f"::warning::{tag} has incomplete release assets. Review manually before replacing any files.")
        return {}
    if registered:
        print(f"{tag} is already published and indexed.")
        return {}
    restore_index(version, assets, release["published_at"])
    return {"action": "register", "version": version}


if __name__ == "__main__":
    sync_upstream.write_github_output(reconcile())
