"""Offline presentation shared by the fnOS portal and the Hermes Gateway."""

import base64
import os
from pathlib import Path
import re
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
    head = head.replace('<html lang="en">', '<html lang="zh-CN" translate="no">')
    head = head.replace("<title>Sign in — Hermes Agent</title>", "<title>登录 — Hermes Agent</title>")
    escaped_css = css.replace("{", "{{").replace("}", "}}")
    body = body.replace('Nous<span class="dot"></span>Research', "Hermes Agent")
    body = body.replace("<h1>Sign in</h1>", "<h1>管理员登录</h1>")
    body = body.replace(
        "<p class=\"subtitle\">Choose a sign-in method to continue to the Hermes Agent dashboard.</p>",
        "<p class=\"subtitle\">请使用管理员账号和密码登录 Hermes Agent 工作台。</p>",
    )
    body = body.replace("Public bind &middot; Auth required", "局域网访问 &middot; 已启用安全登录鉴权")
    return head + '\n<style id="hermes-fnos-theme">' + escaped_css + "</style>" + body


def localize_password_form(form_html: str) -> str:
    if not isinstance(form_html, str):
        return form_html
    out = re.sub(
        r'<div class="form-title">Sign in with (?:Password|Basic Auth)</div>',
        '<div class="form-title">账号密码登录</div>',
        form_html,
    )
    out = re.sub(r'<div class="form-title">Sign in with ([^<]+)</div>', r'<div class="form-title">使用 \1 登录</div>', out)
    out = out.replace('<span class="field-label">Username</span>', '<span class="field-label">管理员账号</span>')
    out = out.replace('<span class="field-label">Password</span>', '<span class="field-label">管理员密码</span>')
    out = out.replace('<button class="provider-btn" type="submit">Sign in</button>', '<button class="provider-btn" type="submit">登录</button>')
    return out


def localize_password_script(script: str) -> str:
    if not isinstance(script, str):
        return script
    replacements = (
        ("'Too many attempts. Please wait and try again.'", "'尝试次数过多，请稍后再试。'"),
        ("'Invalid username or password.'", "'账号或密码错误。'"),
        ("'Sign-in failed. Please try again.'", "'登录失败，请稍后重试。'"),
        ("'Network error. Please try again.'", "'网络异常，请检查连接后重试。'"),
    )
    out = script
    for old, new in replacements:
        out = out.replace(old, new)
    return out


def install_gateway_theme() -> None:
    """Called by the packaged virtualenv only. Never write to a Git checkout."""
    if "gateway" not in sys.argv or not os.getenv("HERMES_APP_DIR"):
        return
    try:
        from hermes_cli.dashboard_auth import login_page

        css = stylesheet(Path(os.environ["HERMES_APP_DIR"]))
        login_page._LOGIN_HTML_TEMPLATE = style_login(login_page._LOGIN_HTML_TEMPLATE, css)
        if hasattr(login_page, "_PASSWORD_FORM_SCRIPT"):
            login_page._PASSWORD_FORM_SCRIPT = localize_password_script(login_page._PASSWORD_FORM_SCRIPT)
        orig_render_form = getattr(login_page, "_render_password_form", None)
        if callable(orig_render_form) and not getattr(orig_render_form, "_fnos_localized", False):
            def _localized_password_form(*args, **kwargs):
                return localize_password_form(orig_render_form(*args, **kwargs))
            _localized_password_form._fnos_localized = True
            login_page._render_password_form = _localized_password_form
    except (ImportError, AttributeError, OSError, ValueError):
        # A different upstream renderer must still be able to serve its own login.
        return
