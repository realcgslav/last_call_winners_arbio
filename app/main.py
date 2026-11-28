"""Arbio voice support MVP server.

  uvicorn app.main:app --reload --port 8000   then open the console URL printed at startup (/?token=...)

Security model (see app/security.py and README "Security"):
  - staff token for the ops console and every staff/ops endpoint and websocket,
  - signed, expiring guest links bound to one booking for the guest page, its REST calls and its websockets.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import security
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
hub = OpsEventHub(max_subscribers=256)
tickets = TicketSystem(settings.db_path, hub, settings.ai_credit_limit_eur)
engine = ArbioDecisionEngine(settings)
worker = CaseWorker(settings, tickets, engine)
replay = Replay(tickets, worker, engine)
app = FastAPI(title="Arbio Voice Support", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")

CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' blob:; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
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
    """'bearer' | 'cookie' | 'query' when the request carries the staff token, else None."""
    if security.is_staff_token(_bearer(headers)):
        return "bearer"
    if security.is_staff_token(cookies.get(security.STAFF_COOKIE)):
        return "cookie"
    if query is not None and security.is_staff_token(query.get("token")):
        return "query"
    return None


def guest_from(headers: Any, query: dict[str, str]) -> str | None:
    """The booking a valid guest link token is bound to (header X-Guest-Token, Bearer, or ?t= / ?token=)."""
    for cand in (headers.get("x-guest-token"), _bearer(headers), query.get("t"), query.get("token")):
        b = security.verify_guest_token(cand) if cand else None
        if b:
            return b
    return None


def require_staff(request: Request) -> str:
    how = staff_from(request.headers, request.cookies)
    if not how:
        raise HTTPException(401, "Staff authentication required")
    if how == "cookie" and request.method not in ("GET", "HEAD") and not security.same_origin(
            request.headers.get("origin"), request.headers.get("host")):
        raise HTTPException(403, "Cross-site request refused")
    return how


class Access:
    def __init__(self, staff: bool, booking: str | None) -> None:
        self.staff, self.booking = staff, booking


def access(request: Request) -> Access:
    return Access(bool(staff_from(request.headers, request.cookies)), guest_from(request.headers, dict(request.query_params)))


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

class SecurityMiddleware:
    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send):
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
        if path.startswith("/api/"):
            from http.cookies import SimpleCookie
            ck = SimpleCookie()
            try:
                ck.load(headers.get("cookie", ""))
            except Exception:
                pass
            is_staff = staff_from(headers, {k: m.value for k, m in ck.items()})
            ip = (scope.get("client") or ("?", 0))[0]
            if not is_staff and not security.REST_LIMIT.hit(ip):
                return await reply(429, "Too many requests, slow down")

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


app.add_middleware(SecurityMiddleware)


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception) -> JSONResponse:
    ref = security.log_exception(f"{request.method} {request.url.path}", exc)
    return JSONResponse({"detail": f"Internal error (ref {ref})"}, status_code=500)


# ---------------------------------------------------------------- startup

@app.on_event("startup")
async def announce_console() -> None:
    base = os.getenv("ARBIO_PUBLIC_URL", "http://localhost:8000").rstrip("/")
    if security.staff_token_generated():
        # Printed once, because nobody else knows the generated token. Set ARBIO_STAFF_TOKEN to keep it stable.
        print(f"[security] ARBIO_STAFF_TOKEN not set: generated one for this run.\n"
              f"[security] Ops console: {base}/?token={security.STAFF_TOKEN}", flush=True)
    else:
        print(f"[security] Ops console: {base}/?token=<ARBIO_STAFF_TOKEN from .env>", flush=True)


@app.on_event("startup")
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


@app.on_event("startup")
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


@app.get("/")
def index(request: Request, token: str | None = None):
    if token is not None:
        if not security.is_staff_token(token):
            return _page("Arbio Guest Line", "That console link is not valid.")
        # Move the token into an HttpOnly, SameSite=Strict cookie and drop it from the address bar (and history).
        r = RedirectResponse("/", status_code=303)
        r.set_cookie(security.STAFF_COOKIE, security.STAFF_TOKEN, httponly=True, samesite="strict",
                     secure=request.url.scheme == "https", max_age=12 * 3600, path="/")
        return r
    if not staff_from(request.headers, request.cookies):
        return _page("Arbio Guest Line", "Staff only. Open the console link printed by the server at startup (/?token=...).")
    return FileResponse(STATIC / "index.html")


@app.get("/logout")
def logout() -> RedirectResponse:
    r = RedirectResponse("/", status_code=303)
    r.delete_cookie(security.STAFF_COOKIE, path="/")
    return r


@app.get("/analytics")
def analytics_page(request: Request):
    if not staff_from(request.headers, request.cookies):
        return _page("Mia analytics", "Staff only. Open the ops console link first.")
    return FileResponse(STATIC / "analytics.html")


@app.get("/guest")
def guest_page(request: Request, a: Access = Depends(access)):
    if not a.booking and not a.staff:
        return _page("Arbio", "This reservation link is not valid or has expired. Please use the latest link from your "
                     "booking confirmation, or contact Arbio.")
    return FileResponse(STATIC / "guest.html")


# ---------------------------------------------------------------- public

@app.get("/api/taxonomy")
def taxonomy() -> list[dict]:
    from app.taxonomy import CATEGORIES
    return CATEGORIES


@app.get("/api/playbooks")
def playbooks() -> list[dict]:
    return serialize_playbooks()


@app.get("/api/health")
def health(request: Request) -> dict:
    if not staff_from(request.headers, request.cookies):
        return {"ok": True}
    return {"ok": True, "api_key": bool(settings.gemini_api_key), "live_model": settings.live_model,
            "decision_model": settings.decision_model, "limits": LIMITS}


# ---------------------------------------------------------------- guest (signed link) or staff

def _guest_view(code: str) -> dict:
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
    return {"booking_code": code, "guest_name": b["guest_name"], "flat_name": b["flat_name"],
            "address": b["flat_address"], "check_in": b["check_in"], "check_out": b["check_out"],
            "wifi_ssid": b["wifi_ssid"], "wifi_password": b["wifi_password"], "stay": stay, "cases": cases}


@app.get("/api/guest")
def guest_me(a: Access = Depends(access)) -> dict:
    """The reservation page of the booking the guest link is bound to."""
    if not a.booking:
        raise HTTPException(401, "Open your reservation link")
    return security.redact_deep(_guest_view(a.booking))


@app.get("/api/guest/{booking_code}")
def guest_view(booking_code: str, a: Access = Depends(access)) -> dict:
    """What the guest's own reservation page shows (no codes)."""
    return security.redact_deep(_guest_view(booking_access(booking_code, a)))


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


@app.post("/api/guest-link")
def guest_link(body: GuestLinkRequest, request: Request, _: str = Depends(require_staff)) -> dict:
    """Staff mint a signed reservation link for one booking (console's guest page, demo picker, test scripts)."""
    if not security.GUEST_LINKS.hit("mint"):
        raise HTTPException(429, "Too many links")
    b = tickets.lookup_booking(body.booking_code)
    if not b or b["booking_code"] == "UNVERIFIED-CALLER":
        raise HTTPException(404, "Reservation not found")
    tok = security.mint_guest_token(b["booking_code"], body.ttl_hours)
    base = str(request.base_url).rstrip("/")
    return {"booking_code": b["booking_code"], "token": tok, "url": f"{base}/guest?t={tok}",
            "expires_at": security.guest_token_expiry(tok)}


@app.get("/api/bookings", dependencies=[Depends(require_staff)])
def bookings() -> list[dict]:
    """For the console's simulated caller ID. Door codes never leave the server."""
    return [security.public_booking(b, staff=True) for b in tickets.list_bookings()]


@app.get("/api/tickets", dependencies=[Depends(require_staff)])
def list_tickets() -> list[dict]:
    return security.redact_deep(tickets.list_tickets())


@app.get("/api/decisions", dependencies=[Depends(require_staff)])
def decisions(limit: int = 20) -> list[dict]:
    return security.redact_deep(tickets.list_decisions(limit))


@app.get("/api/schedule", dependencies=[Depends(require_staff)])
def schedule() -> dict:
    """The shared staff schedule: every cleaner and technician with their jobs (data pack plan + Mia's bookings)."""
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
    return {"deleted": await tickets.clear_all()}


@app.get("/api/analytics", dependencies=[Depends(require_staff)])
async def analytics() -> dict:
    if clickhouse is None:
        return {"enabled": False, "hint": "Set CLICKHOUSE_HOST (and the other CLICKHOUSE_* values) in .env"}
    if _analytics_cache["data"] is not None and time.monotonic() - _analytics_cache["at"] < 5:
        return _analytics_cache["data"]
    data = await asyncio.to_thread(clickhouse.analytics)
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
        raise HTTPException(502, f"ClickHouse reload failed (ref {security.log_exception('analytics reload', exc)})")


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
        await ws.send_text(json.dumps({"type": "snapshot", "payload": {"tickets": security.redact_deep(tickets.list_tickets())}}, default=str))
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
    booking = guest_from(ws.headers, q_params)
    if not booking and staff_from(ws.headers, ws.cookies, q_params) and q_params.get("booking"):
        booking = q_params["booking"]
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

    def keep(e: dict) -> dict | None:
        p = e.get("payload") or {}
        if e.get("type") == "message.new" and str(p.get("booking_code", "")).lower() == code:
            return {"type": "message.new", "payload": {k: p.get(k) for k in ("id", "booking_code", "sim_at", "direction", "sender", "text")}}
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
    guest_booking = guest_from(ws.headers, q_params)
    staff = bool(staff_from(ws.headers, ws.cookies, q_params)) and not guest_booking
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
                pass
    finally:
        security.SESSIONS.release(booking=booking, ip=ip, staff=staff)
        try:
            await ws.close()
        except Exception:
            pass
