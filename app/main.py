"""Arbio voice support MVP server.

  uvicorn app.main:app --reload --port 8000   then open the console URL printed at startup (/?token=...)

Security model (see app/security.py and README "Security"):
  - default deny: every path needs a staff session unless app.security.may_access opens it,
  - staff log in at /login (or open /?token=<ARBIO_STAFF_TOKEN> once) and get a server-side session cookie,
  - signed, expiring guest links (/guest#t=...) bound to one booking for the guest page, its REST calls and websockets.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import mcp_client, security
from app.config import get_settings
from app.decision_engine import ArbioDecisionEngine
from app.live_agent import CallSession
from app.playbooks import serialize_playbooks
from app.case_worker import CaseWorker
from app.replay import Replay
from app.security import LIMITS
from app.ticket_service import VALID_STATUSES, OpsEventHub, TicketSystem

logging.basicConfig(level=os.getenv("ARBIO_LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("arbio.main")
security.install_log_redaction()   # access logs: no tokens, no guest text from query strings

STATIC = Path(__file__).resolve().parent.parent / "static"
settings = get_settings()
if not settings.gemini_api_key:
    # Fail fast with one actionable line instead of the SDK's stack trace: every channel needs Gemini.
    raise SystemExit("GEMINI_API_KEY is not set. Copy .env.example to .env and put your Gemini API key there "
                     "(or export GEMINI_API_KEY), then start again.")
hub = OpsEventHub(max_subscribers=256)
tickets = TicketSystem(settings.db_path, hub, settings.ai_credit_limit_eur)
engine = ArbioDecisionEngine(settings)
worker = CaseWorker(settings, tickets, engine)
replay = Replay(tickets, worker, engine)
app = FastAPI(title="Arbio Voice Support", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
# No inline script anywhere (each page loads its own /static/<page>.js), so a string that slipped into the DOM
# unescaped can never run as code.
CSP = ("default-src 'self'; script-src 'self' blob:; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self' ws: wss:; media-src 'self' blob:; "
       "worker-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),              # guest links carry their token in the URL
    (b"permissions-policy", b"microphone=(self), camera=(), geolocation=()"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (b"content-security-policy", CSP.encode()),
]


# ---------------------------------------------------------------- auth helpers

def _bearer(headers: Any) -> str:
    h = headers.get("authorization") or ""
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


def staff_from(headers: Any, cookies: dict[str, str], query: dict[str, str] | None = None) -> str | None:
    """'bearer' | 'cookie' | 'query' when the request carries staff credentials, else None.
    The cookie holds a server-side session id (never the secret); bearer/query carry the secret (scripts only)."""
    if security.is_staff_token(_bearer(headers)):
        return "bearer"
    if security.is_staff_session(cookies.get(security.STAFF_COOKIE)):
        return "cookie"
    if query is not None and security.is_staff_token(query.get("token")):
        return "query"
    return None


def guest_from(headers: Any, query: dict[str, str], cookies: dict[str, str] | None = None, *,
               staff: bool = False) -> str | None:
    """The booking a valid guest link token is bound to. An explicit token (header X-Guest-Token, ?t= / ?token=)
    always counts; the guest cookie only when the request is not a staff one, so a staff console that once opened
    a guest page keeps acting as staff."""
    for cand in (headers.get("x-guest-token"), query.get("t"), query.get("token"),
                 None if staff else _bearer(headers), None if staff or cookies is None else cookies.get(security.GUEST_COOKIE)):
        b = security.verify_guest_token(cand) if cand else None
        if b:
            return b
    return None


def require_staff(request: Request) -> str:
    how = staff_from(request.headers, request.cookies)
    if not how:
        raise HTTPException(401, "Staff authentication required")
    return how   # cross-site writes are refused for every request in SecurityMiddleware


class Access:
    def __init__(self, staff: bool, booking: str | None) -> None:
        self.staff, self.booking = staff, booking


def access(request: Request) -> Access:
    staff = bool(staff_from(request.headers, request.cookies))
    return Access(staff, guest_from(request.headers, dict(request.query_params), request.cookies, staff=staff))


def booking_access(booking_code: str, a: Access) -> str:
    """A guest token only ever opens its own booking; staff may open any."""
    if a.booking:
        if a.booking.lower() != (booking_code or "").lower():
            raise HTTPException(403, "This link is for another reservation")
        return a.booking
    if a.staff:
        return booking_code
    raise HTTPException(401, "Open your reservation link")


# ---------------------------------------------------------------- middleware: body size, rate limit, headers

def _GUEST_SCOPED(path: str) -> bool:
    return path.startswith(("/api/guest/", "/api/messages/"))


class SecurityMiddleware:
    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            return await self.websocket(scope, receive, send)
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        headers = {k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers", [])}
        path = scope.get("path", "")

        async def reply(status: int, detail: str) -> None:
            body = json.dumps({"detail": detail}).encode()
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
                        + SECURITY_HEADERS})
            await send({"type": "http.response.body", "body": body})

        try:
            if int(headers.get("content-length") or 0) > LIMITS["max_body_bytes"]:
                return await reply(413, "Request body too large")
        except ValueError:
            return await reply(400, "Bad Content-Length")
        method = scope.get("method", "GET")
        if method not in ("GET", "HEAD", "OPTIONS") and not security.same_origin(headers.get("origin"), headers.get("host")):
            return await reply(403, "Cross-site request refused")   # another site open in the same browser
        is_staff, guest, query = self.credentials(scope, headers)
        if path.startswith("/api/"):
            ip = (scope.get("client") or ("?", 0))[0]
            if not is_staff and not security.REST_LIMIT.hit(ip):
                return await reply(429, "Too many requests, slow down")
        # Default deny: a new endpoint is staff-only until app.security.may_access opens it.
        if not security.may_access(path, staff=is_staff, guest=guest) and not (path == "/" and "token" in query):
            if path in security.STAFF_PAGES:
                loc = f"/login?next={path}".encode()
                await send({"type": "http.response.start", "status": 303,
                            "headers": [(b"location", loc), (b"content-length", b"0")] + SECURITY_HEADERS})
                return await send({"type": "http.response.body", "body": b""})
            if path.startswith("/static/"):
                return await reply(404, "Not Found")
            if guest and _GUEST_SCOPED(path):
                return await reply(403, "This link is for another reservation")
            return await reply(401, "Login required")

        seen = {"n": 0}

        async def limited_receive():
            msg = await receive()
            if msg["type"] == "http.request":
                seen["n"] += len(msg.get("body", b""))
                if seen["n"] > LIMITS["max_body_bytes"]:
                    raise HTTPException(413, "Request body too large")
            return msg

        async def send_with_headers(msg):
            if msg["type"] == "http.response.start":
                hs = list(msg.get("headers", []))
                names = {k.lower() for k, _ in hs}
                hs += [h for h in SECURITY_HEADERS if h[0] not in names]
                if path.startswith("/api/"):
                    hs.append((b"cache-control", b"no-store"))
                msg = {**msg, "headers": hs}
            await send(msg)

        return await self.inner(scope, limited_receive, send_with_headers)

    @staticmethod
    def credentials(scope, headers: dict[str, str], *, query_token: bool = False) -> tuple[bool, str | None, dict[str, str]]:
        """(staff?, the guest link's booking, query params) of a request. query_token: a staff secret in ?token=
        counts (websockets, where scripts cannot set a header)."""
        from http.cookies import SimpleCookie
        from urllib.parse import parse_qsl
        ck = SimpleCookie()
        try:
            ck.load(headers.get("cookie", ""))
        except Exception:
            pass   # a malformed Cookie header counts as no cookies (the request is then anonymous)
        cookies = {k: m.value for k, m in ck.items()}
        query = dict(parse_qsl(scope.get("query_string", b"").decode(errors="replace")))
        is_staff = bool(staff_from(headers, cookies, query if query_token else None))
        return is_staff, guest_from(headers, query, cookies, staff=is_staff), query

    async def websocket(self, scope, receive, send):
        """Default deny for websockets too: no staff session and no valid guest link, no socket (each route then
        checks what this caller may see)."""
        headers = {k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers", [])}
        is_staff, guest, _ = self.credentials(scope, headers, query_token=True)
        if not (is_staff or guest):
            return await send({"type": "websocket.close", "code": 4401})
        return await self.inner(scope, receive, send)


app.add_middleware(SecurityMiddleware)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    ref = security.log_exception(f"{request.method} {request.url.path}", exc)
    return JSONResponse({"detail": f"Internal error (ref {ref})"}, status_code=500)


# ---------------------------------------------------------------- startup

async def announce_console() -> None:
    base = os.getenv("ARBIO_PUBLIC_URL", "http://localhost:8000").rstrip("/")
    if security.staff_token_generated():
        # Never printed or logged: written to a file only the owner can read. Set ARBIO_STAFF_TOKEN to keep it stable.
        path = Path(os.getenv("ARBIO_STAFF_TOKEN_FILE", "") or (STATIC.parent / ".staff_token"))
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(security.STAFF_TOKEN + "\n")
            os.chmod(path, 0o600)
            where = f"in {path} (readable only by you)"
        except OSError:
            where = "nowhere (could not write the file): set ARBIO_STAFF_TOKEN in .env"
        print(f"[security] ARBIO_STAFF_TOKEN not set: a staff secret for this run is {where}.\n"
              f"[security] Ops console: {base}/login", flush=True)
    else:
        print(f"[security] Ops console: {base}/login (staff secret = ARBIO_STAFF_TOKEN from .env)", flush=True)
    from app import arbio_data
    if not arbio_data.available():
        print(f"[setup] Arbio's data pack was not found in {arbio_data.DATA_DIR}: running on the built-in sample "
              "bookings, without day replay, stay changes or the staff schedule. Copy the pack into data/ "
              "(README, 'Data pack') and restart for the full demo.", flush=True)


async def start_loop_watchdog() -> None:
    """Logs the blocking line if the event loop freezes > 2 s (a frozen loop drops every open call)."""
    import sys
    import threading
    import traceback

    loop = asyncio.get_running_loop()
    main_thread = threading.get_ident()
    beat = {"t": time.monotonic()}

    async def heartbeat() -> None:
        while True:
            beat["t"] = time.monotonic()
            await asyncio.sleep(0.5)

    def watch() -> None:
        reported = 0.0
        while True:
            time.sleep(1)
            if loop.is_closed() or not loop.is_running():
                return   # server (or a test client) stopped
            lag = time.monotonic() - beat["t"]
            if lag > 2 and time.monotonic() - reported > 10:
                reported = time.monotonic()
                frame = sys._current_frames().get(main_thread)
                print(f"[watchdog] event loop blocked for {lag:.1f}s at:\n" + "".join(traceback.format_stack(frame)[-6:]), flush=True)

    loop.create_task(heartbeat())
    threading.Thread(target=watch, daemon=True).start()


clickhouse = None  # app.analytics.ClickHouseStore when CLICKHOUSE_HOST is set
_analytics_cache: dict[str, Any] = {"at": 0.0, "data": None}


async def start_clickhouse() -> None:
    """Creates the ClickHouse database if needed, loads data/ into it and mirrors every live event (off the loop)."""
    global clickhouse
    from app.analytics import start_clickhouse as start
    clickhouse = await start(hub)


# ---------------------------------------------------------------- pages

def _page(title: str, text: str, status: int = 401) -> HTMLResponse:
    from html import escape
    return HTMLResponse(
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{escape(title)}</title><body style='font:16px/1.5 system-ui,sans-serif;max-width:560px;margin:12vh auto;"
        f"padding:0 16px'><h1 style='font-weight:500'>{escape(title)}</h1><p>{escape(text)}</p></body>", status_code=status)


def _cookie(request: Request, response: Response, name: str, value: str, seconds: int) -> None:
    response.set_cookie(name, value, max_age=max(1, int(seconds)), httponly=True, samesite="strict",
                        secure=request.url.scheme == "https", path="/")


def _client(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.get("/")
def index(request: Request, token: str | None = None):
    if token is not None:
        # One-time bootstrap link: the secret becomes a server-side session cookie and leaves the address bar.
        sid = security.staff_login(token, _client(request))
        if not sid:
            return _page("Arbio Guest Line", "That console link is not valid (or too many attempts: wait a minute).")
        r = RedirectResponse("/", status_code=303)
        _cookie(request, r, security.STAFF_COOKIE, sid, security.STAFF_SESSION_HOURS * 3600)
        return r
    if not staff_from(request.headers, request.cookies):
        return RedirectResponse("/login?next=/", status_code=303)
    return FileResponse(STATIC / "index.html")


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(STATIC / "login.html")


class Login(BaseModel):
    password: str = Field(..., min_length=1, max_length=512)


@app.post("/api/login")
def api_login(body: Login, request: Request, response: Response) -> dict:
    client = _client(request)
    sid = security.staff_login(body.password, client)
    if not sid:
        if security.login_locked(client):
            raise HTTPException(429, "Too many attempts. Try again in a minute.")
        raise HTTPException(401, "Wrong password.")
    _cookie(request, response, security.STAFF_COOKIE, sid, security.STAFF_SESSION_HOURS * 3600)
    return {"ok": True}


def _logout(request: Request, response: Response) -> None:
    security.staff_logout(request.cookies.get(security.STAFF_COOKIE))
    response.delete_cookie(security.STAFF_COOKIE, path="/")
    response.delete_cookie(security.GUEST_COOKIE, path="/")


@app.post("/api/logout")
def api_logout(request: Request, response: Response) -> dict:
    _logout(request, response)
    return {"ok": True}


@app.get("/logout")
def logout(request: Request) -> RedirectResponse:
    r = RedirectResponse("/login", status_code=303)
    _logout(request, r)
    return r


@app.get("/api/me")
def me(a: Access = Depends(access)) -> dict:
    return {"staff": a.staff, "guest": a.booking}


class GuestSession(BaseModel):
    token: str = Field(..., min_length=10, max_length=400)


@app.post("/api/guest-session")
def guest_session(body: GuestSession, request: Request, response: Response) -> dict:
    """The guest page swaps the token from the link's #fragment for an HttpOnly cookie (expires with the token)."""
    code = security.verify_guest_token(body.token)
    if not code:
        raise HTTPException(401, "This link is not valid any more.")
    exp = security.guest_token_expiry(body.token) or 0
    _cookie(request, response, security.GUEST_COOKIE, body.token.strip(), exp - time.time())
    return {"booking_code": code, "expires_at": exp}


@app.get("/analytics")
def analytics_page(request: Request):
    if not staff_from(request.headers, request.cookies):
        return RedirectResponse("/login?next=/analytics", status_code=303)
    return FileResponse(STATIC / "analytics.html")


@app.get("/tech")
def tech_page(request: Request):
    """The technical view: a live graph of the ops event stream (/ws/ops), for staff."""
    if not staff_from(request.headers, request.cookies):
        return RedirectResponse("/login?next=/tech", status_code=303)
    return FileResponse(STATIC / "tech.html")


@app.get("/guest")
def guest_page(request: Request, a: Access = Depends(access)):
    """Open to everyone: the token of a /guest#t=... link is in the fragment, which only the page itself can read.
    The page holds no data; every API call and websocket it makes checks the guest's own token. A legacy
    /guest?t=... link is moved into the cookie and dropped from the address bar."""
    t = request.query_params.get("t")
    if t:
        code = security.verify_guest_token(t)
        if not code:
            return _page("Arbio", "This reservation link is not valid or has expired. Please use the latest link from "
                         "your booking confirmation, or contact Arbio.")
        r = RedirectResponse("/guest", status_code=303)
        _cookie(request, r, security.GUEST_COOKIE, t, (security.guest_token_expiry(t) or 0) - time.time())
        return r
    return FileResponse(STATIC / "guest.html")


# ---------------------------------------------------------------- public

@app.get("/api/taxonomy")
def taxonomy() -> list[dict]:
    from app.taxonomy import CATEGORIES
    return CATEGORIES


@app.get("/api/playbooks", dependencies=[Depends(require_staff)])
def playbooks() -> list[dict]:
    return serialize_playbooks()


@app.get("/api/health")
def health(request: Request) -> dict:
    if not staff_from(request.headers, request.cookies):
        return {"ok": True}
    return {"ok": True, "api_key": bool(settings.gemini_api_key), "live_model": settings.live_model,
            "decision_model": settings.decision_model, "limits": LIMITS}


# ---------------------------------------------------------------- guest (signed link) or staff

def _guest_view(code: str, language: str | None = None) -> dict:
    from app import arbio_data
    b = tickets.lookup_booking(code)
    if not b or b["booking_code"] == "UNVERIFIED-CALLER":
        raise HTTPException(404, "Reservation not found")
    code = b["booking_code"]
    stay = arbio_data.stay_info(code) if arbio_data.available() and code.startswith("rsv-") else {}
    stay = security.scrub(stay, b)
    from app.ticket_service import guest_steps, guest_title
    import re as _re
    m = _re.search(r"lang (\w+)", b.get("guest_tier") or "")
    lang = m.group(1) if m else "en"
    # Only guest-safe steps (guest wording, the guest's language, no internal tasks or names), and no resolved cases.
    cases = [{"id": t["id"], "title": guest_title(t["title"], lang), "status": t["status"], "priority": t["priority"],
              "tasks": [{k: s[k] for k in ("team", "task", "due", "done")} for s in guest_steps(t.get("events", []), lang)]}
             for t in (tickets.get_ticket(x["id"]) for x in b.get("open_tickets", [])) if t and t["status"] != "resolved"]
    # "My requests": every case of this booking (resolved ones too), guest-safe timeline in the language asked for
    # (the page follows the conversation's language) or the booking's.
    from app.ticket_service import GUEST_LANGS, guest_case, guest_lang
    ui = guest_lang(language if language in GUEST_LANGS else lang)
    requests = [guest_case(t, ui) for t in tickets.booking_tickets(code, 12)]
    return {"booking_code": code, "guest_name": b["guest_name"], "flat_name": b["flat_name"],
            "address": b["flat_address"], "check_in": b["check_in"], "check_out": b["check_out"],
            "wifi_ssid": b["wifi_ssid"], "wifi_password": b["wifi_password"], "stay": stay, "cases": cases,
            "language": guest_lang(lang), "ui_language": ui, "requests": requests}


@app.get("/api/guest")
def guest_me(a: Access = Depends(access), lang: str | None = None) -> dict:
    """The reservation page of the booking the guest link is bound to."""
    if not a.booking:
        raise HTTPException(401, "Open your reservation link")
    return security.redact_deep(_guest_view(a.booking, (lang or "")[:5]))


@app.get("/api/guest/{booking_code}")
def guest_view(booking_code: str, a: Access = Depends(access), lang: str | None = None) -> dict:
    """What the guest's own reservation page shows (no codes)."""
    return security.redact_deep(_guest_view(booking_access(booking_code, a), (lang or "")[:5]))


@app.get("/api/messages/{booking_code}")
def get_messages(booking_code: str, a: Access = Depends(access)) -> list[dict]:
    code = booking_access(booking_code, a)
    return security.redact_deep(tickets.messages(code, 100))


class GuestMessage(BaseModel):
    text: str = Field(..., min_length=1, max_length=LIMITS["max_text_chars"])


@app.post("/api/messages/{booking_code}")
async def post_message(booking_code: str, body: GuestMessage, a: Access = Depends(access)) -> dict:
    """The third channel: a written message (like on Airbnb/Booking). The case worker answers it."""
    code = booking_access(booking_code, a)
    b = tickets.lookup_booking(code)
    if not b or b["booking_code"] == "UNVERIFIED-CALLER":
        raise HTTPException(404, "Reservation not found")
    code = b["booking_code"]
    text = security.clean_guest_text(body.text)
    if not text:
        raise HTTPException(422, "Empty message")
    if not security.GUEST_MSG_MIN.hit(code) or not security.GUEST_MSG_HOUR.hit(code):
        raise HTTPException(429, "Too many messages. Please wait a moment; we answer every message.")
    if worker.queue_full(code):
        raise HTTPException(429, "We are still working on your earlier messages. Please wait a moment.")
    await worker.guest_message(code, text)
    return {"ok": True}


# ---------------------------------------------------------------- staff

class GuestLinkRequest(BaseModel):
    booking_code: str = Field(..., min_length=3, max_length=64)
    ttl_hours: float | None = Field(None, gt=0, le=24 * 30)


@app.post("/api/guest-link", dependencies=[Depends(require_staff)])
def guest_link(body: GuestLinkRequest, request: Request) -> dict:
    """Staff mint a signed reservation link for one booking (console's guest page, demo picker, test scripts)."""
    if not security.GUEST_LINKS.hit("mint"):
        raise HTTPException(429, "Too many links")
    b = tickets.lookup_booking(body.booking_code)
    if not b or b["booking_code"] == "UNVERIFIED-CALLER":
        raise HTTPException(404, "Reservation not found")
    tok = security.mint_guest_token(b["booking_code"], body.ttl_hours)
    base = str(request.base_url).rstrip("/")
    return {"booking_code": b["booking_code"], "token": tok, "url": f"{base}/guest#t={tok}", "path": f"/guest#t={tok}",
            "expires_at": security.guest_token_expiry(tok)}


BOOKING_LIST_KEYS = ("booking_code", "guest_name", "flat_name", "guest_phone", "city", "check_in", "check_out", "guest_tier")


@app.get("/api/bookings", dependencies=[Depends(require_staff)])
def bookings(full: int = 0) -> list[dict]:
    """For the console's simulated caller ID: only what the caller list needs (no wifi, emails or codes).
    full=1 (staff scripts such as the swarm checks) adds the rest of the staff view; door codes never leave the server."""
    if full:
        return [security.public_booking(b, staff=True) for b in tickets.list_bookings()]
    return [{k: b.get(k) for k in BOOKING_LIST_KEYS} for b in tickets.list_bookings()]


@app.get("/api/tickets", dependencies=[Depends(require_staff)])
def list_tickets() -> list[dict]:
    return security.redact_deep(tickets.list_tickets())


@app.get("/api/decisions", dependencies=[Depends(require_staff)])
def decisions(limit: int = Query(20, ge=1, le=500)) -> list[dict]:
    return security.redact_deep(tickets.list_decisions(limit))


@app.get("/api/schedule", dependencies=[Depends(require_staff)])
def schedule() -> dict:
    """The shared staff schedule: every cleaner and technician with their jobs (data pack plan + Mia's bookings)."""
    from app import arbio_data
    if not arbio_data.available():   # people, hours and planned jobs all come from the pack
        return {"enabled": False, "reason": "Arbio's data pack is not installed"}
    return tickets.schedule.snapshot()


class ScheduleRelease(BaseModel):
    booking_codes: list[str] = Field(..., max_length=50)


@app.post("/api/schedule/release", dependencies=[Depends(require_staff)])
async def schedule_release(body: ScheduleRelease) -> dict:
    """Frees the staff bookings of these guests (test harness / demo reset between rounds); cases stay."""
    return {"released": await tickets.schedule.release([c[:64] for c in body.booking_codes])}


@app.delete("/api/tickets", dependencies=[Depends(require_staff)])
async def clear_tickets() -> dict:
    await replay.reset(clear_cases=False)
    security.FLAT_ACCESS.reset()   # a fresh board: the hourly code-reset/unlock counters start again too
    return {"deleted": await tickets.clear_all()}


@app.get("/api/analytics", dependencies=[Depends(require_staff)])
async def analytics() -> dict:
    if clickhouse is None:
        return {"enabled": False, "hint": "Set CLICKHOUSE_HOST (and the other CLICKHOUSE_* values) in .env"}
    if _analytics_cache["data"] is not None and time.monotonic() - _analytics_cache["at"] < 5:
        return _analytics_cache["data"]
    data = await clickhouse.analytics()
    _analytics_cache.update(at=time.monotonic(), data=data)
    return data


@app.post("/api/analytics/reload", dependencies=[Depends(require_staff)])
async def analytics_reload() -> dict:
    """Reloads every file in data/ into the pack_* tables (masked; at most once a minute)."""
    if clickhouse is None:
        raise HTTPException(400, "ClickHouse is not configured")
    if not security.ANALYTICS_RELOAD.hit("reload"):
        raise HTTPException(429, "A reload ran less than a minute ago")
    try:
        return {"tables": await asyncio.to_thread(clickhouse.load_data_pack)}
    except Exception as exc:
        raise HTTPException(502, f"ClickHouse reload failed (ref {security.log_exception('analytics reload', exc)})") from None


async def start_mcp() -> None:
    """Connects Tavily's MCP server in the background (only when configured), so the first search in a call is fast.
    ClickHouse's MCP servers are started by app.analytics once the database exists."""
    if mcp_client.tavily_configured():
        app.state.mcp_warm_up = asyncio.create_task(mcp_client.warm_up(mcp_client.tavily))


async def stop_mcp() -> None:
    await asyncio.gather(*(c.close() for c in mcp_client.CONNECTIONS), return_exceptions=True)


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    """Startup in this order: console link and setup warnings, loop watchdog, ClickHouse, Tavily MCP warm-up."""
    await announce_console()
    await start_loop_watchdog()
    await start_clickhouse()
    await start_mcp()
    yield
    await stop_mcp()


app.router.lifespan_context = lifespan


@app.get("/api/mcp", dependencies=[Depends(require_staff)])
def mcp_status() -> dict:
    """Which MCP servers are connected, and the tools they offer (errors are scrubbed of secrets)."""
    return {c.name: c.status() for c in mcp_client.CONNECTIONS}


# ---------- Day replay + case worker ----------

@app.get("/api/situations", dependencies=[Depends(require_staff)])
def situations() -> list[dict]:
    return replay.situations()


class ReplayStart(BaseModel):
    situations: list[str] = Field(..., max_length=30)
    speed: float = Field(120, ge=1, le=600)


@app.post("/api/replay/start", dependencies=[Depends(require_staff)])
async def replay_start(body: ReplayStart) -> dict:
    if not security.REPLAY_START.hit("start"):
        raise HTTPException(429, "Replay was just started")
    return await replay.start(body.situations, body.speed)


@app.post("/api/replay/{action}", dependencies=[Depends(require_staff)])
async def replay_control(action: str) -> dict:
    if action == "pause":
        replay.pause()
    elif action == "resume":
        replay.resume()
    elif action == "next":
        await replay.next_event()
    elif action == "reset":
        await replay.reset()
    else:
        raise HTTPException(404, "unknown action")
    await replay.publish()
    return replay.state()


@app.get("/api/replay/state", dependencies=[Depends(require_staff)])
def replay_state() -> dict:
    return replay.state()


class Recall(BaseModel):
    question: str = Field(..., min_length=1, max_length=500)


@app.post("/api/recall/{booking_code}", dependencies=[Depends(require_staff)])
async def recall_api(booking_code: str, body: Recall) -> dict:
    from app.memory_index import recall
    if not security.RECALL_API.hit("recall"):
        raise HTTPException(429, "Too many recall requests")
    if not tickets.lookup_booking(booking_code):
        raise HTTPException(404, "Reservation not found")
    return security.scrub(await recall(booking_code, body.question, tickets, engine), tickets.lookup_booking(booking_code))


class StatusChange(BaseModel):
    status: str = Field(..., max_length=32)
    agent: str | None = Field(None, max_length=120)
    note: str | None = Field(None, max_length=1000)


@app.post("/api/tickets/{ticket_id}/status", dependencies=[Depends(require_staff)])
async def change_status(ticket_id: str, body: StatusChange) -> dict:
    if body.status not in VALID_STATUSES:
        raise HTTPException(422, f"status must be one of {sorted(VALID_STATUSES)}")
    t = await tickets.update_ticket_status(ticket_id[:32], status=body.status, actor=body.agent or "Human Support Agent",
                                           note=body.note, assigned_agent=body.agent)
    if not t:
        raise HTTPException(404, "Ticket not found")
    return t


# ---------- Support console: what a person on the dashboard can do with a case or a live call ----------

class PriorityChange(BaseModel):
    priority: str = Field(..., max_length=16)
    agent: str | None = Field(None, max_length=120)
    reason: str | None = Field(None, max_length=300)


@app.post("/api/tickets/{ticket_id}/priority", dependencies=[Depends(require_staff)])
async def change_priority(ticket_id: str, body: PriorityChange) -> dict:
    from app.ticket_service import VALID_PRIORITIES
    if body.priority not in VALID_PRIORITIES:
        raise HTTPException(422, f"priority must be one of {list(VALID_PRIORITIES)}")
    t = await tickets.set_priority(ticket_id[:32], body.priority, actor=body.agent or "Human Support Agent",
                                   reason=security.redact_codes(body.reason or ""))
    if not t:
        raise HTTPException(404, "Ticket not found")
    return security.redact_deep(t)


class Assign(BaseModel):
    team: str | None = Field(None, max_length=120)
    to: str | None = Field(None, max_length=120)
    agent: str | None = Field(None, max_length=120)


@app.post("/api/tickets/{ticket_id}/assign", dependencies=[Depends(require_staff)])
async def assign_ticket(ticket_id: str, body: Assign) -> dict:
    if not (body.team or body.to):
        raise HTTPException(422, "Give a team or a person")
    t = await tickets.assign(ticket_id[:32], actor=body.agent or "Human Support Agent", team=body.team, agent=body.to)
    if not t:
        raise HTTPException(404, "Ticket not found")
    return security.redact_deep(t)


class Note(BaseModel):
    text: str = Field(..., min_length=1, max_length=1000)
    agent: str | None = Field(None, max_length=120)


@app.post("/api/tickets/{ticket_id}/note", dependencies=[Depends(require_staff)])
async def add_note(ticket_id: str, body: Note) -> dict:
    """An internal note on the case: staff only, never in the guest's view."""
    t = await tickets.add_staff_note(ticket_id[:32], body.text.strip(), actor=body.agent or "Human Support Agent")
    if not t:
        raise HTTPException(404, "Ticket not found")
    return security.redact_deep(t)


class TaskDone(BaseModel):
    outcome: str | None = Field(None, max_length=300)
    agent: str | None = Field(None, max_length=120)


@app.post("/api/tickets/{ticket_id}/tasks/{task_id}/done", dependencies=[Depends(require_staff)])
async def task_done(ticket_id: str, task_id: int, body: TaskDone) -> dict:
    t = await tickets.set_task_done(ticket_id[:32], task_id, (body.outcome or "done").strip()[:300] or "done",
                                    actor=body.agent or "Human Support Agent")
    if not t:
        raise HTTPException(404, "Task not found")
    return security.redact_deep(t)


class PartnerAnswer(BaseModel):
    """What a team or partner reports for a process step (HOW_WE_WORK.md): a partner's yes/no, a payment, a job."""
    approved: bool | None = None
    decision: str | None = Field(None, max_length=20)
    ready_at: str | None = Field(None, max_length=20)
    outcome: str | None = Field(None, max_length=20)
    cost_eur: int | None = Field(None, ge=0, le=100000)
    note: str | None = Field(None, max_length=300)
    agent: str | None = Field(None, max_length=120)


PARTNER_STEPS = {"stay-change": "answer_stay_change", "cleaning-decision": "partner_cleaning_decision",
                 "repair": "repair_report", "key-returned": "key_returned", "parking-paid": "parking_paid"}


@app.post("/api/process/{booking_code}/{step}", dependencies=[Depends(require_staff)])
async def partner_answer(booking_code: str, step: str, body: PartnerAnswer) -> dict:
    """A team or partner answers a process step (staff only). The case worker then tells the guest."""
    from app.process import parking
    from app.process import tools as process_tools
    from app.sim_clock import clock
    booking = tickets.lookup_booking(booking_code[:64])
    if not booking or step not in PARTNER_STEPS:
        raise HTTPException(404, "Unknown booking or step")
    actor = (body.agent or "Human Support Agent")[:120]
    if step == "parking-paid":
        res = await parking.paid(tickets, booking["booking_code"], clock.now(), actor)
    else:
        cid = await tickets.ensure_case(booking["booking_code"], title=f"Guest request · {booking['flat_name']}",
                                        description=step, resolution_path="general_inquiry", status="in_progress")
        res = await process_tools.run(tickets, booking, cid, PARTNER_STEPS[step], body.model_dump(exclude_none=True), actor)
    if res.get("ok"):
        await worker.submit(booking["booking_code"], {"kind": "partner_answer", "by": actor,
                                                      "text": f"{step}: {res.get('note') or res}"[:500]})
    return security.redact_deep(res)


def _live_calls() -> list:
    from app.live_agent import ACTIVE_CALLS
    return [c for c in list(ACTIVE_CALLS) if c.started.is_set() and not c.closed.is_set()]


@app.get("/api/calls", dependencies=[Depends(require_staff)])
def live_calls() -> list[dict]:
    """The conversations live right now (voice and chat), for the support dashboard. Text is cut short and scrubbed."""
    def short(text: str, booking: dict | None) -> str:
        t = " ".join(security.redact_codes(security.scrub_text(str(text or ""), booking)).split())
        t = security.PHONE_RE.sub("[phone]", security.EMAIL_RE.sub("[email]", t))
        return t if len(t) <= 160 else t[:159].rstrip() + "…"
    out = []
    for c in _live_calls():
        lines = [{"role": r, "text": short(t, c.booking)} for r, t in c.transcript[-6:]]
        out.append({"call_id": c.call_id, "mode": c.mode, "started_at": c.started_at, "ticket_id": c.ticket_id,
                    "escalated": bool(c.escalated), "booking": security.public_booking(c.booking, staff=True),
                    "emotion": (c.emotion_trail[-1] if c.emotion_trail else None), "level": c.last_level,
                    "path": getattr(c, "last_path", None), "lines": lines,
                    "age_s": int(time.monotonic() - c.opened_at)})
    return security.redact_deep(out)


class TakeOver(BaseModel):
    agent: str | None = Field(None, max_length=120)


@app.post("/api/calls/{call_id}/takeover", dependencies=[Depends(require_staff)])
async def take_over_call(call_id: str, body: TakeOver) -> dict:
    """A person takes a live conversation over: Mia hands it on the way she does on her own (case escalated with the
    summary, she tells the guest who takes over, then leaves the call)."""
    call = next((c for c in _live_calls() if c.call_id == call_id[:64]), None)
    if not call:
        raise HTTPException(404, "This conversation is not live any more")
    if call.escalated:
        raise HTTPException(409, "Already handed to a colleague")
    who = body.agent or "Support lead"
    t = await call.handoff(reason=f"{who} took the conversation over from the support dashboard", queue="guest_communication",
                           priority="P1_urgent", path=getattr(call, "last_path", None) or "general_inquiry")
    if not t:
        raise HTTPException(409, "Already handed to a colleague")
    await tickets.add_event(t["id"], actor=who, event_type="staff_note", message=f"{who} took over the live conversation.")
    return {"ok": True, "ticket_id": t["id"], "agent": t.get("assigned_agent")}


class DecideRequest(BaseModel):
    transcript: str = Field(..., max_length=20_000)
    booking_code: str | None = Field(None, max_length=64)
    caller_turns: int = Field(1, ge=1, le=200)


@app.post("/api/decide", dependencies=[Depends(require_staff)])
async def decide(body: DecideRequest) -> dict:
    """Run Decision 1 on a typed transcript, without a voice call (for testing the policy)."""
    booking = tickets.lookup_booking(body.booking_code) if body.booking_code else None
    o = await engine.evaluate(transcript=body.transcript, booking=booking, caller_turns=body.caller_turns)
    return o.to_dict()


# ---------------------------------------------------------------- websockets

def _ws_origin_ok(ws: WebSocket) -> bool:
    """Cross-site websocket hijacking: a browser page from another site never gets in (with or without the cookie)."""
    return security.same_origin(ws.headers.get("origin"), ws.headers.get("host"))


async def _event_stream(ws: WebSocket, q: asyncio.Queue, keep) -> None:
    """Forwards hub events that keep(event) accepts. Ends when the client leaves or the hub dropped this slow queue."""
    async def drain_client() -> None:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return

    reader = asyncio.create_task(drain_client())
    try:
        while not reader.done():
            try:
                event = await asyncio.wait_for(q.get(), 15)
            except asyncio.TimeoutError:
                if not hub.active(q):
                    break
                continue
            out = keep(event)
            if out is not None:
                await ws.send_text(json.dumps(out, default=str))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        reader.cancel()


_stream_count = {"ops": 0, "guest": 0}


@app.websocket("/ws/ops")
async def ops_socket(ws: WebSocket) -> None:
    if not staff_from(ws.headers, ws.cookies, dict(ws.query_params)) or not _ws_origin_ok(ws):
        await ws.close(code=4401)
        return
    if _stream_count["ops"] >= LIMITS["ops_subscribers"]:
        await ws.close(code=1013)
        return
    await ws.accept()
    _stream_count["ops"] += 1
    q = hub.subscribe()
    try:
        # The calls already running, so a staff view opened mid-call (/tech) can show them at once.
        from app.live_agent import ACTIVE_CALLS
        calls = [{"call_id": c.call_id, "mode": c.mode, "booking": security.public_booking(c.booking, staff=True)}
                 for c in list(ACTIVE_CALLS) if c.started.is_set() and not c.closed.is_set()]
        await ws.send_text(json.dumps({"type": "snapshot", "payload": {"tickets": security.redact_deep(tickets.list_tickets()),
                                                                       "calls": security.redact_deep(calls)}}, default=str))
        await _event_stream(ws, q, lambda e: e)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        _stream_count["ops"] -= 1
        hub.unsubscribe(q)


@app.websocket("/ws/guest")
async def guest_socket(ws: WebSocket) -> None:
    """The guest page's own live feed, filtered on the server: only this booking's messages ever reach it."""
    q_params = dict(ws.query_params)
    staff = bool(staff_from(ws.headers, ws.cookies, q_params))
    booking = guest_from(ws.headers, q_params, ws.cookies, staff=staff)
    if not booking and staff and q_params.get("booking"):
        booking = q_params["booking"][:64]
    if not booking or not _ws_origin_ok(ws):
        await ws.close(code=4401)
        return
    if _stream_count["guest"] >= 128:
        await ws.close(code=1013)
        return
    await ws.accept()
    _stream_count["guest"] += 1
    q = hub.subscribe(maxsize=100)
    code = booking.lower()

    import re as _re
    from app.ticket_service import GUEST_LANGS, guest_case, guest_lang
    b = tickets.lookup_booking(code) or {}
    m = _re.search(r"lang (\w+)", b.get("guest_tier") or "")
    want = (q_params.get("lang") or "")[:5]
    ui = guest_lang(want if want in GUEST_LANGS else (m.group(1) if m else "en"))

    def keep(e: dict) -> dict | None:
        p = e.get("payload") or {}
        if e.get("type") == "message.new" and str(p.get("booking_code", "")).lower() == code:
            return {"type": "message.new", "payload": {k: p.get(k) for k in ("id", "booking_code", "sim_at", "direction", "sender", "text")}}
        if e.get("type") in ("ticket.created", "ticket.updated", "ticket.escalated") and \
                str(p.get("booking_code", "")).lower() == code:
            # The guest's own case as their "My requests" view shows it: whitelisted steps, never the raw timeline.
            return {"type": "case", "payload": guest_case(p, ui)}
        if e.get("type") == "tickets.cleared":
            return {"type": "cases.cleared", "payload": {}}
        return None

    try:
        await _event_stream(ws, q, keep)
    finally:
        _stream_count["guest"] -= 1
        hub.unsubscribe(q)


@app.websocket("/ws/call")
async def call_socket(ws: WebSocket, booking: str | None = None, issue: str | None = None, mode: str = "voice",
                      opening: str | None = None, standby: int = 0) -> None:
    q_params = dict(ws.query_params)
    is_staff = bool(staff_from(ws.headers, ws.cookies, q_params))
    guest_booking = guest_from(ws.headers, q_params, ws.cookies, staff=is_staff)
    staff = is_staff and not guest_booking
    if not _ws_origin_ok(ws) or not (staff or guest_booking):
        await ws.close(code=4401)
        return
    if guest_booking:
        # The booking comes from the signed link. A guest can never pass another booking id.
        if booking and booking.lower() != guest_booking.lower():
            await ws.close(code=4403)
            return
        booking = guest_booking
    booking = (booking or "")[:64] or None
    ip = (ws.client.host if ws.client else "?")
    refused = security.SESSIONS.acquire(booking=booking, ip=ip, staff=staff)
    await ws.accept()
    if refused:
        await ws.send_text(json.dumps({"type": "error", "message": f"Mia is busy: {refused}. Please try again in a minute."}))
        await ws.close(code=1013)
        return
    try:
        if not settings.gemini_api_key:
            await ws.send_text(json.dumps({"type": "error", "message": "The assistant is not configured on this server."}))
            await ws.close()
            return
        call = CallSession(ws, settings, tickets, engine, booking, reported_issue=issue, mode=mode, opening=opening,
                           standby=bool(standby), staff_view=staff)
        try:
            await call.run()
        except Exception as exc:
            ref = security.log_exception("call", exc)
            try:
                await ws.send_text(json.dumps({"type": "error", "message": f"The call failed (ref {ref}). Please try again."}))
            except Exception:
                pass   # the client is already gone; the error is logged with its ref
    finally:
        security.SESSIONS.release(booking=booking, ip=ip, staff=staff)
        try:
            await ws.close()
        except Exception:
            pass   # already closed by the client or by the call
