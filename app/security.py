"""Security plumbing: who may see what (staff sessions, signed guest links, default-deny path rules), rate and session
limits, redaction of codes and third-party data. This is the ONLY auth module (the earlier app/auth.py was merged here).

Authentication model
  - Staff (ops console, analytics, every staff/ops endpoint, /ws/ops, replay, schedule, clear, MCP status):
    one secret, ARBIO_STAFF_TOKEN (ARBIO_STAFF_PASSWORD is accepted as an alias; random at startup when both are
    unset, written to .staff_token with mode 600 and never printed). It is exchanged for a random, server-side, revocable
    12 h session in the HttpOnly SameSite=Strict cookie `arbio_staff`, either on the login page (/login, POST
    /api/login) or by opening /?token=<secret> once. The cookie never holds the secret itself. Wrong secrets are
    locked out per client (5 per minute). Scripts send `Authorization: Bearer <secret>` (or `?token=` on websockets).
  - Guests: an HMAC-SHA256 signed, expiring (72 h) link token bound to ONE booking (secret ARBIO_LINK_SECRET).
    Links are /guest#t=<token>: the token sits in the fragment, so it never reaches server logs or a Referer. The
    page swaps it for the HttpOnly cookie `arbio_guest` (POST /api/guest-session). Scripts may send it as the
    `X-Guest-Token` header or `?t=`. The server derives the booking from the token; a guest can never pass another id.
  - Everything is refused by default (may_access): only PUBLIC paths are open, a guest reaches only the paths of
    their own booking, every other path needs staff. A new endpoint is therefore staff-only until opened here.

  python -m app.security guest-link rsv-3eeb36b503f1 [--token]   prints a guest link (needs ARBIO_LINK_SECRET in .env)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable
from typing import Any

from app.config import BASE_DIR  # noqa: F401  (loads .env)

log = logging.getLogger("arbio.security")

# ---------------------------------------------------------------- settings / limits


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)).strip())
    except ValueError:
        return default


LIMITS = {
    "max_live_sessions": _int("ARBIO_MAX_LIVE_SESSIONS", 16),          # every open /ws/call (each is a paid Live session)
    "max_sessions_per_booking": _int("ARBIO_MAX_SESSIONS_PER_BOOKING", 3),  # guest links: standby + call + one spare
    "max_sessions_per_ip": _int("ARBIO_MAX_SESSIONS_PER_IP", 8),        # guest links only (staff count against the total)
    "standby_timeout_s": _int("ARBIO_STANDBY_TIMEOUT_S", 180),          # pre-connected session waiting for "start"
    "call_idle_timeout_s": _int("ARBIO_CALL_IDLE_TIMEOUT_S", 300),      # no guest turn for this long: the call ends
    "call_max_duration_s": _int("ARBIO_CALL_MAX_DURATION_S", 1800),     # hard cap per conversation
    "max_ws_text_bytes": 8_000,                                         # one JSON frame from the browser
    "max_ws_audio_bytes": 64_000,                                       # one PCM chunk (~2 s at 16 kHz)
    "max_audio_frames_per_s": 60,
    "max_text_chars": 2_000,                                            # typed message / opening / guest message
    "text_turns_per_min": 20,                                           # typed turns per live chat (each runs Decision 1)
    "max_body_bytes": 64_000,                                           # any REST request body
    "tool_calls_per_conversation": _int("ARBIO_TOOL_BUDGET", 80),
    "tool_calls_per_turn": 12,
    "guest_messages_per_min": 6,                                        # per booking
    "guest_messages_per_hour": 60,
    "rest_per_min_per_ip": _int("ARBIO_REST_PER_MIN", 240),             # unauthenticated / guest REST
    "ops_subscribers": 32,
    "web_search_per_conversation": 8,
    "web_search_per_min_global": 30,
    "web_search_per_caller_per_hour": 12,                               # per booking, all channels together
    "web_search_cache_s": 600,
    "flat_access_actions_per_hour": 3,                                  # reset code / remote unlock, per booking
    "guest_link_ttl_h": _int("ARBIO_GUEST_LINK_TTL_H", 72),
}

# ---------------------------------------------------------------- secrets

_generated: dict[str, bool] = {}


def _secret(name: str) -> str:
    v = os.getenv(name, "").strip()
    if v:
        _generated[name] = False
        return v
    v = secrets.token_urlsafe(32)
    os.environ[name] = v          # same value for the whole process (and its threads)
    _generated[name] = True
    return v


def _staff_secret() -> str:
    for name in ("ARBIO_STAFF_TOKEN", "ARBIO_STAFF_PASSWORD"):   # the password name is an alias for the same secret
        v = os.getenv(name, "").strip()
        if v:
            _generated["ARBIO_STAFF_TOKEN"] = False
            if len(v) < 12:
                log.warning("the staff secret is shorter than 12 characters: use a long random value")
            return v
    return _secret("ARBIO_STAFF_TOKEN")


STAFF_TOKEN = _staff_secret()
LINK_SECRET = _secret("ARBIO_LINK_SECRET")
STAFF_COOKIE = "arbio_staff"
GUEST_COOKIE = "arbio_guest"
STAFF_SESSION_HOURS = 12
LOGIN_MAX_FAILURES, LOGIN_LOCK_S = 5, 60


def staff_token_generated() -> bool:
    return _generated.get("ARBIO_STAFF_TOKEN", False)


def is_staff_token(candidate: str | None) -> bool:
    if not candidate:
        return False
    return hmac.compare_digest(candidate.strip().encode(), STAFF_TOKEN.encode())


# ---------------------------------------------------------------- staff sessions (login page or /?token=)

_staff_sessions: dict[str, float] = {}          # sha256 of the session id -> expiry (the cookie never holds the secret)
_login_failures: dict[str, list[float]] = {}    # client -> times of recent wrong secrets
_session_lock = threading.Lock()


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def login_locked(client: str, now: float | None = None) -> bool:
    t = now if now is not None else time.time()
    with _session_lock:
        recent = [x for x in _login_failures.get(client, []) if t - x < LOGIN_LOCK_S]
        if recent:
            _login_failures[client] = recent
        else:
            _login_failures.pop(client, None)
        return len(recent) >= LOGIN_MAX_FAILURES


def staff_login(secret: str | None, client: str) -> str | None:
    """A new staff session id for the right secret, else None (wrong secret, or this client is locked out)."""
    if login_locked(client):
        return None
    if not is_staff_token(secret):
        with _session_lock:
            if len(_login_failures) > 20_000:
                _login_failures.clear()
            _login_failures.setdefault(client, []).append(time.time())
        return None
    now = time.time()
    with _session_lock:
        _login_failures.pop(client, None)
        for k in [k for k, exp in _staff_sessions.items() if exp < now]:
            del _staff_sessions[k]
        if len(_staff_sessions) > 1_000:                 # bounded: the oldest sessions go first
            for k in sorted(_staff_sessions, key=_staff_sessions.get)[:500]:
                del _staff_sessions[k]
        sid = secrets.token_urlsafe(32)
        _staff_sessions[_sha(sid)] = now + STAFF_SESSION_HOURS * 3600
    return sid


def staff_logout(sid: str | None) -> None:
    with _session_lock:
        _staff_sessions.pop(_sha(sid or ""), None)


def is_staff_session(sid: str | None) -> bool:
    if not sid or len(sid) > 200:
        return False
    return _staff_sessions.get(_sha(sid), 0) > time.time()


# ---------------------------------------------------------------- default-deny path rules

PUBLIC_PATHS = {"/guest", "/login", "/logout", "/favicon.ico", "/api/health", "/api/taxonomy", "/api/me",
                "/api/login", "/api/logout", "/api/guest-session"}
STAFF_PAGES = {"/", "/analytics", "/tech"}                 # sent to the login page instead of a 401
_GUEST_PATH = re.compile(r"/api/(?:guest|messages)/([^/]+)")


def may_access(path: str, *, staff: bool, guest: str | None) -> bool:
    """Default deny. Pages under /static/*.html are only served through their routes (which check access)."""
    if path.startswith("/static/"):
        return not path.lower().endswith((".html", ".htm"))
    if staff or path in PUBLIC_PATHS:
        return True
    if path == "/api/guest":
        return bool(guest)
    m = _GUEST_PATH.fullmatch(path)
    return bool(m and guest and m.group(1).lower() == guest.lower())


# ---------------------------------------------------------------- signed guest links

def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(msg: str) -> str:
    return _b64(hmac.new(LINK_SECRET.encode(), msg.encode(), hashlib.sha256).digest())


def mint_guest_token(booking_code: str, ttl_hours: float | None = None, now: float | None = None) -> str:
    """g1.<booking b64>.<expiry unix>.<HMAC-SHA256 b64>; bound to one booking, expires."""
    exp = int((now or time.time()) + 3600 * (ttl_hours if ttl_hours is not None else LIMITS["guest_link_ttl_h"]))
    body = f"g1.{_b64(booking_code.encode())}.{exp}"
    return f"{body}.{_sign(body)}"


def verify_guest_token(token: str | None, now: float | None = None) -> str | None:
    """The booking the token is bound to, or None (malformed, tampered or expired)."""
    if not token or len(token) > 400:
        return None
    parts = token.strip().split(".")
    if len(parts) != 4 or parts[0] != "g1":
        return None
    body = ".".join(parts[:3])
    if not hmac.compare_digest(_sign(body), parts[3]):
        return None
    try:
        exp = int(parts[2])
        booking = _unb64(parts[1]).decode()
    except Exception:
        return None
    if exp < (now or time.time()):
        return None
    return booking


def guest_token_expiry(token: str) -> int | None:
    try:
        return int(token.split(".")[2])
    except Exception:
        return None


# ---------------------------------------------------------------- rate limits

class RateLimiter:
    """Sliding-window counter per key. Memory is bounded: old keys are pruned."""

    def __init__(self, limit: int, window_s: float, max_keys: int = 20_000) -> None:
        self.limit, self.window, self.max_keys = limit, window_s, max_keys
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float | None = None) -> bool:
        """Counts one hit; False when the key is over its limit (the hit is then not counted)."""
        t = now if now is not None else time.monotonic()
        with self._lock:
            q = self._hits.get(key)
            if q is None:
                if len(self._hits) >= self.max_keys:
                    self._prune(t)
                q = self._hits[key] = deque()
            while q and t - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(t)
            return True

    def _prune(self, t: float) -> None:
        for k in [k for k, q in self._hits.items() if not q or t - q[-1] > self.window]:
            del self._hits[k]
        if len(self._hits) >= self.max_keys:   # still full: drop the oldest half
            for k in list(self._hits)[: self.max_keys // 2]:
                del self._hits[k]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class SessionLimiter:
    """Concurrent paid Live sessions: overall, per booking and per IP (the last two only for guest links)."""

    def __init__(self) -> None:
        self.total = 0
        self.by_booking: dict[str, int] = {}
        self.by_ip: dict[str, int] = {}
        self._lock = threading.Lock()

    def acquire(self, *, booking: str | None, ip: str, staff: bool) -> str | None:
        """None when granted, else the reason it is refused."""
        with self._lock:
            if self.total >= LIMITS["max_live_sessions"]:
                return "too many live conversations right now"
            if not staff:
                if booking and self.by_booking.get(booking, 0) >= LIMITS["max_sessions_per_booking"]:
                    return "too many open conversations for this reservation"
                if self.by_ip.get(ip, 0) >= LIMITS["max_sessions_per_ip"]:
                    return "too many open conversations from this address"
            self.total += 1
            if not staff:
                if booking:
                    self.by_booking[booking] = self.by_booking.get(booking, 0) + 1
                self.by_ip[ip] = self.by_ip.get(ip, 0) + 1
            return None

    def release(self, *, booking: str | None, ip: str, staff: bool) -> None:
        with self._lock:
            self.total = max(0, self.total - 1)
            if not staff:
                for d, k in ((self.by_booking, booking), (self.by_ip, ip)):
                    if k and k in d:
                        d[k] -= 1
                        if d[k] <= 0:
                            del d[k]


SESSIONS = SessionLimiter()
REST_LIMIT = RateLimiter(LIMITS["rest_per_min_per_ip"], 60)
GUEST_MSG_MIN = RateLimiter(LIMITS["guest_messages_per_min"], 60)
GUEST_MSG_HOUR = RateLimiter(LIMITS["guest_messages_per_hour"], 3600)
FLAT_ACCESS = RateLimiter(LIMITS["flat_access_actions_per_hour"], 3600)
WEB_SEARCH_GLOBAL = RateLimiter(LIMITS["web_search_per_min_global"], 60)
WEB_SEARCH_PER_CALLER = RateLimiter(LIMITS["web_search_per_caller_per_hour"], 3600)
REPLAY_START = RateLimiter(1, 3)
ANALYTICS_RELOAD = RateLimiter(1, 60)
RECALL_API = RateLimiter(20, 60)
GUEST_LINKS = RateLimiter(120, 60)


# ---------------------------------------------------------------- errors

def error_ref() -> str:
    return uuid.uuid4().hex[:8]


def log_exception(where: str, exc: BaseException) -> str:
    """Logs the details server-side (secrets scrubbed) and returns the short reference for the client."""
    ref = error_ref()
    log.error("[%s] %s: %s: %s", ref, where, type(exc).__name__, scrub_secrets(str(exc))[:2000])
    return ref


def scrub_secrets(text: str) -> str:
    out = text or ""
    for name in ("GEMINI_API_KEY", "TAVILY_API_KEY", "CLICKHOUSE_PASSWORD", "ARBIO_STAFF_TOKEN", "ARBIO_STAFF_PASSWORD",
                 "ARBIO_LINK_SECRET"):
        v = os.getenv(name, "").strip()
        if v and len(v) >= 4:
            out = out.replace(v, "***")
    return re.sub(r"(?i)(key|token|password|secret)=([^&\s]+)", r"\1=***", out)


class RedactQueryFilter(logging.Filter):
    """Access logs never contain tokens (staff, guest links) or guest text passed in a query string."""
    RX = re.compile(r"(?i)([?&](?:token|t|opening|issue|key|password)=)[^&\s\"]*")

    def _red(self, v: Any) -> Any:
        return scrub_secrets(self.RX.sub(r"\1***", v)) if isinstance(v, str) else v

    def filter(self, record: logging.LogRecord) -> bool:
        # Redact each argument in place: uvicorn's access formatter unpacks record.args.
        if isinstance(record.args, tuple):
            record.args = tuple(self._red(a) for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: self._red(v) for k, v in record.args.items()}
        record.msg = self._red(record.msg)
        return True


def install_log_redaction() -> None:
    f = RedactQueryFilter()
    for name in ("uvicorn.access", "uvicorn.error", "uvicorn", "arbio"):
        lg = logging.getLogger(name)
        if not any(isinstance(x, RedactQueryFilter) for x in lg.filters):
            lg.addFilter(f)


# ---------------------------------------------------------------- privileged note channel

NOTE_MARKER_RE = re.compile(
    r"\[?\s*(?:ARBIO\s*)?SUPERVISOR[\s_-]*NOTE[^\]\n]*\]?|\[?\s*BACK\s*OFFICE\s*UPDATE[^\]\n]*\]?|<<<\s*\w*|\w*\s*>>>",
    re.I)


def neutralise_markers(text: str) -> str:
    """Guest (or web) text can never look like a privileged supervisor note or a quoted back-office block."""
    return NOTE_MARKER_RE.sub("[removed]", text or "")


def clean_guest_text(text: str | None, limit: int | None = None) -> str:
    t = (text or "").replace("\x00", "")
    t = re.sub(r"[​-‏‪-‮⁠-⁤﻿]", "", t)   # zero-width / bidi tricks
    return neutralise_markers(t).strip()[: limit or LIMITS["max_text_chars"]]


# ---------------------------------------------------------------- redaction: door codes and third-party data

CODE_WITHHELD = "[code withheld]"
_known_codes: set[str] = set()
_CODE_WORDS = (r"code|codes|pin|pins|passcode|zugangscode|türcode|tuercode|haustürcode|haustuercode|torcode|"
               r"key ?box|keybox|lock ?box|schlüsselbox|schluesselbox|schlüsseltresor|kod|kodu|kodem|código|codice")
CONTEXT_CODE_RE = re.compile(rf"(?i)\b({_CODE_WORDS})\b([^\d\n]{{0,25}}?)(?<![\d.,:/-])(\d[\d#*]{{2,9}})(?![\d.,:/]\d)")
RSV_RE = re.compile(r"(?i)\brsv-[0-9a-f]{12}\b")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"(?<![\w+-])(?:(?:\+|00)[1-9]\d?|0\d)[\d \-/()]{6,}\d")   # +49 / 0049 / 030 ..., not dates
_known_re: re.Pattern | None = None


def register_codes(codes: Iterable[str]) -> None:
    global _known_re
    new = {str(c).strip().rstrip("#") for c in codes if c and len(str(c).strip().rstrip("#")) >= 3
           and str(c).strip().rstrip("#").lower() not in ("n/a", "none", "not issued", "see check-in guide")}
    if new - _known_codes:
        _known_codes.update(new)
        alts = "|".join(sorted((re.escape(c) for c in _known_codes), key=len, reverse=True))
        _known_re = re.compile(rf"(?<![\w])(?:{alts})#?(?![\w])")


def redact_codes(text: str) -> str:
    if not text:
        return text
    if _known_re is not None:
        text = _known_re.sub(CODE_WITHHELD, text)
    return CONTEXT_CODE_RE.sub(lambda m: m.group(1) + m.group(2) + CODE_WITHHELD, text)


_name_re_cache: dict[str, re.Pattern | None] = {}


def _pack_guest_names() -> dict[str, tuple[str, str, str]]:
    """booking -> (full name, email, phone) for every guest in the data pack."""
    try:
        from app import arbio_data
        if not arbio_data.available():
            return {}
        return {r["resourceId"]: ((r["guest"].get("fullName") or "").strip(), (r["guest"].get("email") or "").lower(),
                                  re.sub(r"\D", "", r["guest"].get("phone") or ""))
                for r in arbio_data._pack()["reservations"]}
    except Exception:
        return {}


_GUESTS: dict[str, tuple[str, str, str]] | None = None


def _guests() -> dict[str, tuple[str, str, str]]:
    global _GUESTS
    if _GUESTS is None:
        _GUESTS = _pack_guest_names()
    return _GUESTS


def _other_names_re(own_name: str) -> re.Pattern | None:
    key = own_name.lower()
    if key in _name_re_cache:
        return _name_re_cache[key]
    own_tokens = set(re.findall(r"\w+", key))
    names: set[str] = set()
    for full, _, _ in _guests().values():
        if not full or full.lower() == key:
            continue
        names.add(full)
        parts = full.split()
        if len(parts) > 1 and len(parts[-1]) >= 4 and parts[-1].lower() not in own_tokens:
            names.add(parts[-1])
    pat = (re.compile(r"(?<!\w)(?:" + "|".join(sorted((re.escape(n) for n in names), key=len, reverse=True)) + r")(?!\w)", re.I)
           if names else None)
    _name_re_cache[key] = pat
    return pat


def scrub_text(text: str, own: dict[str, Any] | None = None) -> str:
    """For anything sent to an LLM or a third party: codes withheld, other guests' names/emails/phones removed."""
    if not isinstance(text, str) or not text:
        return text
    text = redact_codes(text)
    own = own or {}
    own_email = (own.get("guest_email") or "").lower()
    own_phone = re.sub(r"\D", "", own.get("guest_phone") or "")
    text = EMAIL_RE.sub(lambda m: m.group(0) if own_email and m.group(0).lower() == own_email else "[email removed]", text)
    text = PHONE_RE.sub(lambda m: m.group(0) if own_phone and re.sub(r"\D", "", m.group(0))[-7:] == own_phone[-7:]
                        else ("[phone removed]" if len(re.sub(r"\D", "", m.group(0))) >= 9 else m.group(0)), text)
    pat = _other_names_re(own.get("guest_name") or "")
    if pat is not None:
        text = pat.sub("another guest", text)
    own_code = (own.get("booking_code") or "").lower()
    if own_code:   # tenant isolation: another reservation's id never reaches this guest's context
        text = RSV_RE.sub(lambda m: m.group(0) if m.group(0).lower() == own_code else "[another booking]", text)
    return text


SENSITIVE_KEYS = {"smart_lock_pin", "pin", "code", "defaultcode", "accesscode", "access_code", "passcode"}


def scrub(obj: Any, own: dict[str, Any] | None = None, _depth: int = 0) -> Any:
    """Deep copy of obj that is safe for an LLM context, a tool result or a browser."""
    if _depth > 30:
        return None
    if isinstance(obj, str):
        return scrub_text(obj, own)
    if isinstance(obj, dict):
        return {k: (CODE_WITHHELD if str(k).lower() in SENSITIVE_KEYS and obj[k] not in (None, "", "n/a") else
                    scrub(v, own, _depth + 1)) for k, v in obj.items() if k != "open_tickets"}
    if isinstance(obj, (list, tuple)):
        return [scrub(v, own, _depth + 1) for v in obj]
    return obj


def redact_deep(obj: Any, _depth: int = 0) -> Any:
    """Codes withheld everywhere in obj (keeps names: for staff views, the event hub and logs)."""
    if _depth > 30:
        return None
    if isinstance(obj, str):
        return redact_codes(obj)
    if isinstance(obj, dict):
        return {k: (CODE_WITHHELD if str(k).lower() in SENSITIVE_KEYS and obj[k] not in (None, "", "n/a") else
                    redact_deep(v, _depth + 1)) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_deep(v, _depth + 1) for v in obj]
    return obj


def public_booking(b: dict[str, Any] | None, *, staff: bool = False) -> dict[str, Any] | None:
    """A booking as it may leave the server. Door codes never; guests get only what their reservation page shows."""
    if not b:
        return None
    if staff:
        return {k: v for k, v in b.items() if k not in ("smart_lock_pin", "open_tickets")}
    keep = ("booking_code", "guest_name", "flat_name", "flat_address", "city", "check_in", "check_out")
    return {k: b.get(k) for k in keep}


def sensitive_values(booking: dict[str, Any] | None) -> list[str]:
    """Values of this conversation that must never go into a web search query (the street and house number too:
    searches use the zip code, district and city)."""
    if not booking:
        return []
    street = (booking.get("flat_address") or "").split(",")[0].strip()
    vals = [booking.get("booking_code"), booking.get("guest_phone"), booking.get("guest_email"),
            booking.get("wifi_password"), booking.get("smart_lock_pin"), booking.get("guest_name"),
            street if re.search(r"\d", street) else None]
    vals += [p for p in (booking.get("guest_name") or "").split() if len(p) >= 3]
    return [str(v) for v in vals if v and str(v).strip() and str(v).lower() not in ("n/a", "none", "unverified caller")]


# ---------------------------------------------------------------- web origin check (cross-site websocket hijacking)

def same_origin(origin: str | None, host: str | None) -> bool:
    """True when there is no Origin (non-browser client) or it matches the Host we were reached on
    (localhost, 127.0.0.1 and ::1 count as the same host on the same port)."""
    if not origin:
        return True
    if not host:
        return False
    from urllib.parse import urlsplit
    try:
        o = urlsplit(origin.strip())
        h = urlsplit("//" + host.strip())
        o_host, h_host = (o.hostname or "").lower(), (h.hostname or "").lower()
        o_port = o.port or (443 if o.scheme == "https" else 80)
        h_port = h.port or o_port
    except ValueError:
        return False
    if o.scheme not in ("http", "https"):
        return False
    loop = {"localhost", "127.0.0.1", "::1"}
    return o_port == h_port and (o_host == h_host or (o_host in loop and h_host in loop))


def public_url() -> str:
    """Base URL for links printed outside a request (startup log, CLI). ARBIO_PUBLIC_URL wins; on Coolify the
    platform's own COOLIFY_URL / COOLIFY_FQDN is read, so a changed domain needs no setting. Links minted for the
    console come from the request itself (`/api/guest-link`) and never use this."""
    for name in ("ARBIO_PUBLIC_URL", "COOLIFY_URL", "COOLIFY_FQDN"):
        first = (os.getenv(name) or "").split(",")[0].strip().rstrip("/")
        if first:
            return first if "://" in first else f"https://{first}"
    return "http://localhost:8000"


# ---------------------------------------------------------------- CLI

def _cli(argv: list[str]) -> int:
    token_only = "--token" in argv
    argv = [a for a in argv if a != "--token"]
    if len(argv) >= 2 and argv[0] == "guest-link":
        if _generated.get("ARBIO_LINK_SECRET"):
            print("ARBIO_LINK_SECRET is not set in .env/env: the server would not accept this link. "
                  "Use POST /api/guest-link with the staff token instead.", file=sys.stderr)
            return 2
        tok = mint_guest_token(argv[1], float(argv[2]) if len(argv) > 2 else None)
        if token_only:
            print(tok)
            return 0
        base = public_url()
        print(json.dumps({"booking_code": argv[1], "token": tok, "url": f"{base}/guest#t={tok}",
                          "expires_at": guest_token_expiry(tok)}))
        return 0
    print("usage: python -m app.security guest-link <booking_code> [ttl_hours] [--token]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
