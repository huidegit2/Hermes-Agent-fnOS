"""Short-lived authentication for the first-boot and update portal."""

from __future__ import annotations

import base64
from collections import OrderedDict, deque
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import threading
import time

_SESSION_KEY = secrets.token_bytes(32)
_SESSION_TTL_SECONDS = 15 * 60
_AUTH_FAILURES: OrderedDict[str, deque[float]] = OrderedDict()
_AUTH_FAILURES_LOCK = threading.Lock()
_AUTH_INFLIGHT: dict[str, int] = {}
_AUTH_TOTAL_INFLIGHT = 0
_AUTH_FAILURE_LIMIT = 8
_AUTH_FAILURE_WINDOW = 60.0
_AUTH_CLIENT_LIMIT = 4096
_AUTH_GLOBAL_INFLIGHT_LIMIT = 4
_DUMMY_SALT = b"hermes-portal-auth-salt"
_DUMMY_HASH = hashlib.scrypt(b"invalid-password", salt=_DUMMY_SALT, n=2**14, r=8, p=1, dklen=32)


def _yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        try:
            import json
            return str(json.loads(value))
        except (ValueError, TypeError):
            return value[1:-1]
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].replace("''", "'")
    return value.split(" #", 1)[0].strip()


def _config_credentials(config_path: Path) -> tuple[str, str, str]:
    """Read Hermes dashboard credentials without loading its optional YAML dependencies."""
    if not config_path.is_file():
        return "", "", ""
    dashboard_indent: int | None = None
    auth_indent: int | None = None
    values: dict[str, str] = {}
    for raw in config_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        match = re.match(r"([^:#]+):(?:\s*(.*))?$", raw.lstrip())
        if not match:
            continue
        key, value = match.group(1).strip(), match.group(2) or ""
        if dashboard_indent is None:
            if indent == 0 and key == "dashboard":
                dashboard_indent = indent
            continue
        if indent <= dashboard_indent:
            dashboard_indent = indent if indent == 0 and key == "dashboard" else None
            auth_indent = None
            continue
        if auth_indent is None:
            if indent > dashboard_indent and key == "basic_auth":
                auth_indent = indent
            continue
        if indent <= auth_indent:
            auth_indent = indent if key == "basic_auth" else None
            continue
        if indent > auth_indent and key in {"username", "password_hash", "password"}:
            values[key] = _yaml_scalar(value)
    return values.get("username", ""), values.get("password_hash", ""), values.get("password", "")


def _check_scrypt(password: str, encoded: str) -> bool:
    """Always perform one bounded scrypt, including for missing or malformed hashes."""
    try:
        scheme, n_text, r_text, p_text, salt_text, digest_text = encoded.split("$")
        n, r, p = int(n_text), int(r_text), int(p_text)
        salt = base64.b64decode(salt_text, validate=True)
        expected = base64.b64decode(digest_text, validate=True)
        if scheme == "scrypt" and n > 1 and n <= 2**14 and not n & (n - 1) and 0 < r <= 8 and p == 1 and len(salt) >= 8 and len(expected) == 32:
            actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected), maxmem=0)
            return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError, OverflowError, MemoryError):
        pass
    actual = hashlib.scrypt(password.encode("utf-8"), salt=_DUMMY_SALT, n=2**14, r=8, p=1, dklen=32)
    hmac.compare_digest(actual, _DUMMY_HASH)
    return False


def redact_url_credentials(value: str) -> str:
    """Remove user-info from URLs before portal logs are exposed to clients."""
    return re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/@\s]+@", r"\1[redacted]@", value)


def _begin_attempt(client: str) -> bool:
    global _AUTH_TOTAL_INFLIGHT
    now = time.monotonic()
    with _AUTH_FAILURES_LOCK:
        attempts = _AUTH_FAILURES.get(client)
        while attempts and now - attempts[0] >= _AUTH_FAILURE_WINDOW:
            attempts.popleft()
        if attempts is not None and not attempts:
            _AUTH_FAILURES.pop(client, None)
            attempts = None
        elif attempts is not None:
            _AUTH_FAILURES.move_to_end(client)
        if ((len(attempts) if attempts is not None else 0) + _AUTH_INFLIGHT.get(client, 0) >= _AUTH_FAILURE_LIMIT
                or _AUTH_TOTAL_INFLIGHT >= _AUTH_GLOBAL_INFLIGHT_LIMIT):
            return False
        _AUTH_INFLIGHT[client] = _AUTH_INFLIGHT.get(client, 0) + 1
        _AUTH_TOTAL_INFLIGHT += 1
        return True


def _record_failure(client: str) -> None:
    global _AUTH_TOTAL_INFLIGHT
    with _AUTH_FAILURES_LOCK:
        attempts = _AUTH_FAILURES.get(client)
        if attempts is None:
            attempts = deque()
            _AUTH_FAILURES[client] = attempts
        else:
            _AUTH_FAILURES.move_to_end(client)
        attempts.append(time.monotonic())
        while len(_AUTH_FAILURES) > _AUTH_CLIENT_LIMIT:
            _AUTH_FAILURES.popitem(last=False)
        inflight = _AUTH_INFLIGHT.get(client, 0) - 1
        if inflight > 0:
            _AUTH_INFLIGHT[client] = inflight
        else:
            _AUTH_INFLIGHT.pop(client, None)
        _AUTH_TOTAL_INFLIGHT = max(0, _AUTH_TOTAL_INFLIGHT - 1)


def _finish_success(client: str) -> None:
    global _AUTH_TOTAL_INFLIGHT
    with _AUTH_FAILURES_LOCK:
        inflight = _AUTH_INFLIGHT.get(client, 0) - 1
        if inflight > 0:
            _AUTH_INFLIGHT[client] = inflight
        else:
            _AUTH_INFLIGHT.pop(client, None)
        _AUTH_TOTAL_INFLIGHT = max(0, _AUTH_TOTAL_INFLIGHT - 1)


def authenticate(username: str, password: str, expected_username: str, pending_password: Path, config_path: Path, client: str) -> bool:
    if not _begin_attempt(client):
        return False
    try:
        if pending_password.is_file():
            expected_user = expected_username
            try:
                pending = pending_password.read_text(encoding="utf-8", errors="replace").splitlines()
                expected_password = pending[0] if pending else ""
            except OSError:
                expected_password = ""
            valid = bool(expected_password) and hmac.compare_digest(username.encode(), expected_user.encode()) and hmac.compare_digest(password.encode(), expected_password.encode())
        else:
            expected_user, password_hash, config_password = _config_credentials(config_path)
            expected_user = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_USERNAME", "").strip() or expected_user or expected_username
            env_password = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD", "").strip()
            env_hash = os.environ.get("HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH", "").strip()
            username_ok = hmac.compare_digest(username.encode(), expected_user.encode())
            if env_password:
                password_ok = hmac.compare_digest(password.encode(), env_password.encode())
            elif env_hash or password_hash:
                password_ok = _check_scrypt(password, env_hash or password_hash)
            else:
                password_ok = bool(config_password) and hmac.compare_digest(password.encode(), config_password.encode())
            valid = bool(password_hash or env_hash or env_password or config_password) and username_ok and password_ok
        if not valid:
            _record_failure(client)
        else:
            _finish_success(client)
        return valid
    except Exception:
        _record_failure(client)
        raise


def make_session_cookie() -> str:
    expires = str(int(time.time()) + _SESSION_TTL_SECONDS)
    signature = hmac.new(_SESSION_KEY, expires.encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def valid_session_cookie(cookie: str) -> bool:
    try:
        expires, signature = cookie.split(".", 1)
        if int(expires) < int(time.time()):
            return False
    except (ValueError, TypeError):
        return False
    expected = hmac.new(_SESSION_KEY, expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected)
