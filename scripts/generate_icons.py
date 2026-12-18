#!/usr/bin/env python3
"""Generate fnOS required PNG icons directly from official upstream Hermes Agent artwork."""

from pathlib import Path
import struct
import zlib

ROOT = Path(__file__).resolve().parent.parent
SRC_PNG = ROOT / "assets" / "desktop-icon-dark.png"

TARGETS = [
    (ROOT / "ICON.PNG", 64),
    (ROOT / "ICON_256.PNG", 256),
    (ROOT / "app" / "ui" / "images" / "icon_64.png", 64),
    (ROOT / "app" / "ui" / "images" / "icon_256.png", 256),
]


def main() -> None:
    if not SRC_PNG.is_file():
        raise SystemExit(f"Missing official upstream icon: {SRC_PNG}")

    try:
        from PIL import Image
    except ImportError as exc:
        raise SystemExit(
            "Pillow is required to generate icons (install python3-pil or pillow)"
        ) from exc

    img = Image.open(SRC_PNG).convert("RGBA")
    for dest, size in TARGETS:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if img.size == (size, size):
            out = img
        else:
            out = img.resize((size, size), Image.Resampling.LANCZOS)
        out.save(dest, format="PNG", optimize=True)
        print(f"Generated {dest.relative_to(ROOT)} ({size}x{size})")


if __name__ == "__main__":
    main()
