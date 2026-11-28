"""Arbio voice support MVP server.

  uvicorn app.main:app --reload --port 8000   then open http://localhost:8000
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import auth, mcp_client
from app.config import get_settings
from app.decision_engine import ArbioDecisionEngine
from app.live_agent import CallSession
from app.playbooks import serialize_playbooks
from app.case_worker import CaseWorker
from app.replay import Replay
from app.ticket_service import OpsEventHub, TicketSystem

STATIC = Path(__file__).resolve().parent.parent / "static"
settings = get_settings()
hub = OpsEventHub()
tickets = TicketSystem(settings.db_path, hub, settings.ai_credit_limit_eur)
engine = ArbioDecisionEngine(settings)
worker = CaseWorker(settings, tickets, engine)
replay = Replay(tickets, worker, engine)
app = FastAPI(title="Arbio Voice Support")
app.mount("/static", StaticFiles(directory=STATIC), name="static")
auth.announce()


# ---------- access control (rules in app/auth.py; websockets check themselves below) ----------

@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.scope["path"]
    if request.method not in ("GET", "HEAD", "OPTIONS") and not auth.same_origin(request.headers):
        return JSONResponse({"detail": "Cross-site request refused"}, 403)
    staff, guest = auth.is_staff(request.cookies), auth.guest_code(request.cookies.get(auth.GUEST_COOKIE))
    if not auth.may_access(path, staff=staff, guest=guest):
        if path in auth.STAFF_PAGES:
            return RedirectResponse(f"/login?next={path}", 303)
        return JSONResponse({"detail": "Login required"}, 401)
    response = await call_next(request)
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def set_cookie(request: Request, response: Response, name: str, value: str, seconds: int) -> None:
    response.set_cookie(name, value, max_age=seconds, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")


class Login(BaseModel):
    password: str


@app.post("/api/login")
async def login(body: Login, request: Request, response: Response) -> dict:
    client = request.client.host if request.client else "unknown"
    token = auth.login(body.password, client)
    if not token:
        if auth.locked(client):
            raise HTTPException(429, "Too many attempts. Try again in a minute.")
        raise HTTPException(401, "Wrong password.")
    set_cookie(request, response, auth.STAFF_COOKIE, token, auth.STAFF_HOURS * 3600)
    return {"ok": True}


@app.post("/api/logout")
async def logout(request: Request, response: Response) -> dict:
    auth.logout(request.cookies.get(auth.STAFF_COOKIE))
    response.delete_cookie(auth.STAFF_COOKIE)
    response.delete_cookie(auth.GUEST_COOKIE)
    return {"ok": True}


@app.get("/api/me")
async def me(request: Request) -> dict:
    return {"staff": auth.is_staff(request.cookies), "guest": auth.guest_code(request.cookies.get(auth.GUEST_COOKIE))}


class GuestSession(BaseModel):
    token: str


@app.post("/api/guest-session")
async def guest_session(body: GuestSession, request: Request, response: Response) -> dict:
    """The guest page swaps the token from the guest's personal link for a cookie."""
    code = auth.guest_code(body.token)
    if not code:
        raise HTTPException(401, "This link is not valid any more.")
    set_cookie(request, response, auth.GUEST_COOKIE, body.token, auth.GUEST_DAYS * 86400)
    return {"booking_code": code}


@app.get("/api/guest-link/{booking_code}")
async def guest_link(booking_code: str) -> dict:
    """Staff only: the personal link to send to a guest. The token sits after # so it never reaches server logs."""
    b = tickets.lookup_booking(booking_code)
    if not b or b["booking_code"] == "UNVERIFIED-CALLER":
        raise HTTPException(404, "Reservation not found")
    return {"path": "/guest#t=" + auth.guest_token(b["booking_code"])}


@app.get("/login")
def login_page() -> FileResponse:
    return FileResponse(STATIC / "login.html")


@app.on_event("startup")
async def start_loop_watchdog() -> None:
    """Logs the blocking line if the event loop freezes > 2 s (a frozen loop drops every open call)."""
    import sys
    import threading
    import time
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
            lag = time.monotonic() - beat["t"]
            if lag > 2 and time.monotonic() - reported > 10:
                reported = time.monotonic()
                frame = sys._current_frames().get(main_thread)
                print(f"[watchdog] event loop blocked for {lag:.1f}s at:\n" + "".join(traceback.format_stack(frame)[-6:]), flush=True)

    loop.create_task(heartbeat())
    threading.Thread(target=watch, daemon=True).start()


clickhouse = None  # app.analytics.ClickHouseStore when CLICKHOUSE_HOST is set


@app.on_event("startup")
async def start_clickhouse() -> None:
    """Creates the ClickHouse database if needed, loads data/ into it and mirrors every live event (off the loop)."""
    global clickhouse
    from app.analytics import start_clickhouse as start
    clickhouse = await start(hub)


@app.get("/api/analytics")
async def analytics() -> dict:
    if clickhouse is None:
        return {"enabled": False, "hint": "Set CLICKHOUSE_HOST (and the other CLICKHOUSE_* values) in .env"}
    return await clickhouse.analytics()


@app.on_event("startup")
async def start_mcp() -> None:
    """Connects Tavily's MCP server in the background, so the first search in a call is fast.
    ClickHouse's MCP server is started by app.analytics once the database exists."""
    if os.getenv("TAVILY_API_KEY", "").strip():
        app.state.mcp_warm_up = asyncio.create_task(mcp_client.warm_up(mcp_client.tavily))


@app.on_event("shutdown")
async def stop_mcp() -> None:
    await asyncio.gather(*(c.close() for c in mcp_client.CONNECTIONS))


@app.get("/api/mcp")
async def mcp_status() -> dict:
    """Which MCP servers are connected, and the tools they offer."""
    return {c.name: c.status() for c in mcp_client.CONNECTIONS}


@app.post("/api/analytics/reload")
async def analytics_reload() -> dict:
    """Reloads every file in data/ into the pack_* tables."""
    if clickhouse is None:
        raise HTTPException(400, "ClickHouse is not configured")
    try:
        return {"tables": await asyncio.to_thread(clickhouse.load_data_pack)}
    except Exception as exc:
        raise HTTPException(502, f"ClickHouse: {exc}")


@app.get("/analytics")
def analytics_page() -> FileResponse:
    return FileResponse(STATIC / "analytics.html")


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/guest")
def guest_page() -> FileResponse:
    return FileResponse(STATIC / "guest.html")


@app.get("/api/taxonomy")
def taxonomy() -> list[dict]:
    from app.taxonomy import CATEGORIES
    return CATEGORIES


@app.get("/api/guest/{booking_code}")
def guest_view(booking_code: str) -> dict:
    """What the guest's own reservation page shows (no codes)."""
    from app import arbio_data
    b = tickets.lookup_booking(booking_code)
    if not b or b["booking_code"] == "UNVERIFIED-CALLER":
        raise HTTPException(404, "Reservation not found")
    stay = arbio_data.stay_info(booking_code) if arbio_data.available() else {}
    cases = [{"id": t["id"], "title": t["title"], "status": t["status"], "priority": t["priority"],
              "tasks": [e["metadata"] for e in t.get("events", []) if e["event_type"] == "task"]}
             for t in b.get("open_tickets", [])]
    return {"booking_code": b["booking_code"], "guest_name": b["guest_name"], "flat_name": b["flat_name"],
            "address": b["flat_address"], "check_in": b["check_in"], "check_out": b["check_out"],
            "wifi_ssid": b["wifi_ssid"], "wifi_password": b["wifi_password"], "stay": stay, "cases": cases}


@app.get("/api/health")
def health() -> dict:
    return {"ok": True, "api_key": bool(settings.gemini_api_key), "live_model": settings.live_model,
            "decision_model": settings.decision_model}


@app.get("/api/bookings")
def bookings() -> list[dict]:
    """Staff only, and only what the caller list needs: never lock codes, wifi or email addresses."""
    keep = ("booking_code", "guest_name", "flat_name", "guest_phone")
    return [{k: b[k] for k in keep} for b in tickets.list_bookings()]


@app.get("/api/tickets")
def list_tickets() -> list[dict]:
    return tickets.list_tickets()


@app.get("/api/decisions")
def decisions(limit: int = 20) -> list[dict]:
    return tickets.list_decisions(limit)


@app.get("/api/playbooks")
def playbooks() -> list[dict]:
    return serialize_playbooks()


@app.delete("/api/tickets")
async def clear_tickets() -> dict:
    await replay.reset(clear_cases=False)
    return {"deleted": await tickets.clear_all()}


# ---------- Day replay + case worker ----------

@app.get("/api/situations")
def situations() -> list[dict]:
    return replay.situations()


class ReplayStart(BaseModel):
    situations: list[str]
    speed: float = 120


@app.post("/api/replay/start")
async def replay_start(body: ReplayStart) -> dict:
    return await replay.start(body.situations, body.speed)


@app.post("/api/replay/{action}")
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


@app.get("/api/replay/state")
def replay_state() -> dict:
    return replay.state()


@app.get("/api/messages/{booking_code}")
def get_messages(booking_code: str) -> list[dict]:
    return tickets.messages(booking_code, 100)


class GuestMessage(BaseModel):
    text: str


@app.post("/api/messages/{booking_code}")
async def post_message(booking_code: str, body: GuestMessage) -> dict:
    """The third channel: a written message (like on Airbnb/Booking). The case worker answers it."""
    if not tickets.lookup_booking(booking_code):
        raise HTTPException(404, "Reservation not found")
    await worker.guest_message(booking_code, body.text.strip()[:2000])
    return {"ok": True}


class Recall(BaseModel):
    question: str


@app.post("/api/recall/{booking_code}")
async def recall_api(booking_code: str, body: Recall) -> dict:
    from app.memory_index import recall
    return await recall(booking_code, body.question, tickets, engine)


class StatusChange(BaseModel):
    status: str
    agent: str | None = None
    note: str | None = None


@app.post("/api/tickets/{ticket_id}/status")
async def change_status(ticket_id: str, body: StatusChange) -> dict:
    t = await tickets.update_ticket_status(ticket_id, status=body.status, actor=body.agent or "Human Support Agent",
                                           note=body.note, assigned_agent=body.agent)
    if not t:
        raise HTTPException(404, "Ticket not found")
    return t


class DecideRequest(BaseModel):
    transcript: str
    booking_code: str | None = None
    caller_turns: int = 1


@app.post("/api/decide")
async def decide(body: DecideRequest) -> dict:
    """Run Decision 1 on a typed transcript, without a voice call (for testing the policy)."""
    booking = tickets.lookup_booking(body.booking_code) if body.booking_code else None
    o = await engine.evaluate(transcript=body.transcript, booking=booking, caller_turns=body.caller_turns)
    return o.to_dict()


@app.websocket("/ws/guest")
async def guest_socket(ws: WebSocket, booking: str) -> None:
    """New messages of one booking, for the guest page."""
    if not auth.same_origin(ws.headers) or not auth.may_use_booking(ws.cookies, booking):
        await ws.close(1008)
        return
    await ws.accept()
    q = hub.subscribe()
    try:
        while True:
            event = await q.get()
            if event["type"] == "message.new" and event["payload"].get("booking_code") == booking:
                await ws.send_text(json.dumps(event, default=str))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.unsubscribe(q)


@app.websocket("/ws/ops")
async def ops_socket(ws: WebSocket) -> None:
    if not auth.same_origin(ws.headers) or not auth.is_staff(ws.cookies):
        await ws.close(1008)
        return
    await ws.accept()
    q = hub.subscribe()
    try:
        await ws.send_text(json.dumps({"type": "snapshot", "payload": {"tickets": tickets.list_tickets()}}, default=str))
        while True:
            event = await q.get()
            await ws.send_text(json.dumps(event, default=str))
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.unsubscribe(q)


@app.websocket("/ws/call")
async def call_socket(ws: WebSocket, booking: str | None = None, issue: str | None = None, mode: str = "voice",
                      opening: str | None = None, standby: int = 0) -> None:
    # Without a booking (an unknown caller) only the staff console may connect.
    if not auth.same_origin(ws.headers) or not auth.may_use_booking(ws.cookies, booking or None):
        await ws.close(1008)
        return
    await ws.accept()
    if not settings.gemini_api_key:
        await ws.send_text(json.dumps({"type": "error", "message": "GEMINI_API_KEY is missing in .env"}))
        await ws.close()
        return
    call = CallSession(ws, settings, tickets, engine, booking or None, reported_issue=issue, mode=mode, opening=opening,
                       standby=bool(standby))
    try:
        await call.run()
    except Exception as exc:
        try:
            await ws.send_text(json.dumps({"type": "error", "message": f"Call failed: {exc}"}))
        except Exception:
            pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
