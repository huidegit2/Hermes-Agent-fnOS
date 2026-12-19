"""Offline presentation shared by the fnOS portal and the Hermes Gateway."""

import base64
import os
from pathlib import Path
import sys


def stylesheet(app_dir: Path) -> str:
    css = (app_dir / "server/portal.css").read_text(encoding="utf-8")
    icon = (app_dir / "ui/images/icon_64.png").read_bytes()
    return css.replace("__HERMES_ICON__", base64.b64encode(icon).decode("ascii"))


def style_login(template: str, css: str) -> str:
    # Hermes 1.0.x uses str.format on this template. Keep its provider forms,
    # password script and reverse-proxy handling entirely upstream-owned.
    if not isinstance(template, str) or not all(part in template for part in (
        "{provider_buttons}", "{password_script}", "<style>", "</style>", 'class="provider-list"'
    )):
        return template
    head, _, rest = template.partition("<style>")
    _, _, body = rest.partition("</style>")
    head = "\n".join(line for line in head.splitlines()
                     if not (line.lstrip().startswith("<link ") and "https://fonts.g" in line))
    escaped_css = css.replace("{", "{{").replace("}", "}}")
    body = body.replace('Nous<span class="dot"></span>Research', 'Hermes Agent')
    return head + '\n<style id="hermes-fnos-theme">' + escaped_css + '</style>' + body


def install_gateway_theme() -> None:
    """Called by the packaged virtualenv only. Never write to a Git checkout."""
    if "gateway" not in sys.argv or not os.getenv("HERMES_APP_DIR"):
        return
    try:
        from hermes_cli.dashboard_auth import login_page

        css = stylesheet(Path(os.environ["HERMES_APP_DIR"]))
        login_page._LOGIN_HTML_TEMPLATE = style_login(login_page._LOGIN_HTML_TEMPLATE, css)
    except (ImportError, AttributeError, OSError, ValueError):
        # A different upstream renderer must still be able to serve its own login.
        return
