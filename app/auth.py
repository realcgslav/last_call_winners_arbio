"""Who may see what: staff log in with a password, a guest holds a signed link to their own booking.

Everything is refused by default. Only the paths in PUBLIC are open, a guest reaches only their own booking,
and every other path needs a staff session. A new endpoint is therefore staff-only until someone opens it here.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from app.config import BASE_DIR  # noqa: F401  (also loads .env)

STAFF_COOKIE = "arbio_staff"
GUEST_COOKIE = "arbio_guest"
STAFF_HOURS = 12
GUEST_DAYS = 30
MAX_FAILURES, LOCK_SECONDS = 5, 60

PUBLIC = {"/guest", "/login", "/favicon.ico", "/api/health", "/api/taxonomy", "/api/me", "/api/login", "/api/logout",
          "/api/guest-session"}
STAFF_PAGES = {"/", "/analytics"}                      # sent to the login page instead of a 401
GUEST_PATH = re.compile(r"/api/(?:guest|messages)/([^/]+)")

_generated = not os.getenv("ARBIO_STAFF_PASSWORD", "").strip()
_password = os.getenv("ARBIO_STAFF_PASSWORD", "").strip() or secrets.token_urlsafe(9)
_secret = (os.getenv("ARBIO_LINK_SECRET", "").strip() or secrets.token_hex(32)).encode()
_sessions: dict[str, float] = {}                       # sha256 of the token -> expiry
_failures: dict[str, list[float]] = {}                 # client -> times of recent wrong passwords


def announce() -> None:
    if _generated:
        print(f"[auth] ARBIO_STAFF_PASSWORD is not set. Staff password for this run: {_password}", flush=True)


# ---------- staff ----------

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def locked(client: str) -> bool:
    recent = [t for t in _failures.get(client, []) if time.time() - t < LOCK_SECONDS]
    if recent:
        _failures[client] = recent
    else:
        _failures.pop(client, None)
    return len(recent) >= MAX_FAILURES


def login(password: str, client: str) -> str | None:
    """A new session token, or None for a wrong password or too many attempts."""
    if locked(client):
        return None
    if not hmac.compare_digest(password.encode(), _password.encode()):
        _failures.setdefault(client, []).append(time.time())
        return None
    _failures.pop(client, None)
    now = time.time()
    for key in [k for k, exp in _sessions.items() if exp < now]:
        del _sessions[key]
    token = secrets.token_urlsafe(32)
    _sessions[_hash(token)] = now + STAFF_HOURS * 3600
    return token


def logout(token: str | None) -> None:
    _sessions.pop(_hash(token or ""), None)


def is_staff(cookies: Any) -> bool:
    return _sessions.get(_hash(cookies.get(STAFF_COOKIE) or ""), 0) > time.time()


# ---------- guests ----------

def _sign(text: str) -> str:
    return hmac.new(_secret, text.encode(), hashlib.sha256).hexdigest()


def guest_token(booking_code: str, days: float = GUEST_DAYS) -> str:
    text = f"{booking_code}.{int(time.time() + days * 86400)}"
    return f"{text}.{_sign(text)}"


def guest_code(token: str | None) -> str | None:
    """The booking this token is for, if it is genuine and not expired."""
    parts = (token or "").rsplit(".", 2)
    if len(parts) != 3:
        return None
    code, expires, signature = parts
    if not hmac.compare_digest(_sign(f"{code}.{expires}").encode(), signature.encode()):
        return None
    return code if int(expires) > time.time() else None


# ---------- rules ----------

def may_access(path: str, *, staff: bool, guest: str | None) -> bool:
    if staff or path in PUBLIC or path.startswith("/static/"):
        return True
    m = GUEST_PATH.fullmatch(path)
    return bool(m and guest and m.group(1) == guest)


def may_use_booking(cookies: Any, booking_code: str | None) -> bool:
    """For websockets: staff may open any (or no) booking, a guest only their own."""
    if is_staff(cookies):
        return True
    guest = guest_code(cookies.get(GUEST_COOKIE))
    return bool(guest and booking_code == guest)


def same_origin(headers: Any) -> bool:
    """Another site open in the same browser must not act with these cookies."""
    origin = headers.get("origin")
    return not origin or urlsplit(origin).netloc == headers.get("host")
