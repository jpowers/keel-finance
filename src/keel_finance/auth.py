"""Passcode for opening the app from another device (your phone on your home Wi-Fi).

The app on this computer never asks: requests from this machine (127.0.0.1 / ::1) go straight through.
Anything else must sign in once with KEEL_PASSCODE; the phone then keeps a cookie for 90 days.

The cookie holds an HMAC of the passcode made with a random key kept next to the database, so it can't be
forged, it reveals nothing about the passcode, and changing the passcode signs every device out.

Note: a reverse proxy running on this computer (for example `tailscale serve`) makes every visitor look
local, which would skip the passcode. Connect to this computer's address directly instead.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import secrets
import threading
import time
from urllib.parse import urlsplit

from . import config

PASSCODE_ENV = "KEEL_PASSCODE"
MIN_LENGTH = 6
COOKIE = "keel_session"
MAX_AGE = 90 * 24 * 3600
MAX_FAILURES, LOCKOUT_SECONDS = 5, 15 * 60

_failures: dict[str, list[float]] = {}
_lock = threading.Lock()


def passcode() -> str | None:
    return (os.environ.get(PASSCODE_ENV) or "").strip() or None


def passcode_problem() -> str | None:
    """Why the passcode can't be used for phone access, or None if it's fine."""
    code = passcode()
    if not code:
        return f"Set {PASSCODE_ENV} in your .env file first (at least {MIN_LENGTH} characters)."
    if len(code) < MIN_LENGTH:
        return f"{PASSCODE_ENV} is too short: use at least {MIN_LENGTH} characters."
    return None


def is_local(host: str | None) -> bool:
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


# Names this computer's browser uses to reach Keel. A request from this computer addressed to any
# other name is a DNS-rebinding attempt: a website pointing its own domain at 127.0.0.1 to read your data.
LOCAL_NAMES = {"localhost", "127.0.0.1", "::1"}


def hostname(host_header: str | None) -> str:
    """'Example.com:8765' -> 'example.com', '[::1]:8765' -> '::1'."""
    try:
        return urlsplit("//" + (host_header or "")).hostname or ""
    except ValueError:
        return ""


def same_site(request_headers) -> bool:
    """False if a browser says this request came from another website (cross-site request forgery).

    Browsers send Sec-Fetch-Site on every request, and Origin on POSTs. Requests without either
    (curl, scripts on this computer) aren't from a web page, so they pass.
    """
    site = request_headers.get("sec-fetch-site")
    if site is not None:
        return site in ("same-origin", "none")
    origin = request_headers.get("origin")
    if origin is None:
        return True
    try:
        return urlsplit(origin).netloc.lower() == (request_headers.get("host") or "").lower()
    except ValueError:
        return False


def _key() -> bytes:
    path = config.db_path().parent / "session.key"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(secrets.token_bytes(32))
    return path.read_bytes()


def session_token() -> str:
    return hmac.new(_key(), (passcode() or "").encode(), hashlib.sha256).hexdigest()


def valid_session(cookie: str | None) -> bool:
    return bool(cookie) and passcode_problem() is None and hmac.compare_digest(cookie, session_token())


def attempt(client: str, entered: str) -> str | None:
    """Check a sign-in. Returns an error message, or None on success."""
    now = time.monotonic()
    with _lock:
        recent = [t for t in _failures.get(client, []) if now - t < LOCKOUT_SECONDS]
        _failures[client] = recent
        if len(recent) >= MAX_FAILURES:
            return "Too many wrong tries. Wait 15 minutes and try again."
        if passcode_problem() is None and hmac.compare_digest(entered.strip().encode(), (passcode() or "").encode()):
            _failures.pop(client, None)
            return None
        recent.append(now)
        left = MAX_FAILURES - len(recent)
        return "Wrong passcode." + (f" {left} tries left." if left <= 2 else "")
