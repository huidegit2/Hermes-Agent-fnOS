#!/usr/bin/env python3
from pathlib import Path
import os

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = [
    "build.sh",
    "fnpack.json",
    "scripts/*.sh",
    "scripts/*.py",
    "tests/*.py",
    "app/server/*.py",
    "app/server/*.html",
    "app/server/*.css",
    "app/scripts/*.sh",
    "app/runtime/lowmem/*.py",
    "cmd/*",
    "wizard/*",
    "manifest",
    "config/*",
    "app/ui/config",
    ".github/workflows/*.yml",
    "docs/*.md",
    "*.md",
    "LICENSE",
    ".gitignore",
]
for pat in PATTERNS:
    for p in ROOT.glob(pat):
        if p.is_file():
            raw = p.read_bytes()
            if raw.startswith(b"\xef\xbb\xbf"):
                raw = raw[3:]
            fixed = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
            if fixed != raw or p.read_bytes().startswith(b"\xef\xbb\xbf"):
                p.write_bytes(fixed)
for pat in ("build.sh", "scripts/*.sh", "app/server/*.py", "app/scripts/*.sh", "cmd/*"):
    for p in ROOT.glob(pat):
        if p.is_file():
            os.chmod(p, 0o755)
print("LF normalization and chmod +x complete.")
