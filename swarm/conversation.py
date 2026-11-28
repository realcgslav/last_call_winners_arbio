"""One simulated guest conversation: websocket live chat with Mia and/or the message channel, fully recorded."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import websockets

from .common import Endpoint, backoff_sleep, now_iso
from .guest_sim import GuestSim

HOLDING = re.compile(r"(moment|let me|i'll check|checking|one sec|look(ing)? (it )?up|augenblick|ich schaue|ich prüfe|schau|sekunde|"
                     r"chwil|sprawdz|sprawdzę|instant|je vérifie|je regarde|un attimo|controllo|verifico|momento|reviso|compruebo|"
                     r"\.\.\.|…)\s*[.!]?\s*$", re.I)


@dataclass
class RunCtx:
    endpoint: Endpoint
    sim: GuestSim
    http: httpx.AsyncClient
    settle_s: float = 6.0
    holding_settle_s: float = 15.0
    turn_wait_s: float = 120.0
    ready_timeout_s: float = 90.0
    connect_retries: int = 3
    msg_wait_s: float = 180.0
    use_standby: bool = True
    verbose: bool = False


class GroupGate:
    """All members of a contention group connect, then start their first message at the same moment."""

    def __init__(self, n: int, timeout: float = 150.0):
        self.n, self.timeout, self.count = n, timeout, 0
        self.ev = asyncio.Event()
        self.t0: float | None = None

    async def arrive_and_wait(self) -> float:
        self.count += 1
        if self.count >= self.n:
            self.t0 = time.time()
            self.ev.set()
        try:
            await asyncio.wait_for(self.ev.wait(), self.timeout)
        except asyncio.TimeoutError:
            if not self.ev.is_set():
                self.t0 = time.time()
                self.ev.set()
        return self.t0 or time.time()


@dataclass
class Rec:
    """The recording of one conversation."""
    conv_id: str
    t0: float = field(default_factory=time.monotonic)
    events: list[dict[str, Any]] = field(default_factory=list)
    turns: list[dict[str, Any]] = field(default_factory=list)       # what the guest saw: guest / agent / system lines
    turn_stats: list[dict[str, Any]] = field(default_factory=list)  # per guest turn: latencies, sim output
    errors: list[dict[str, Any]] = field(default_factory=list)
    verbose: bool = False

    def t(self) -> float:
        return round(time.monotonic() - self.t0, 3)

    def add(self, kind: str, **data: Any) -> dict[str, Any]:
        e = {"t": self.t(), "ts": now_iso(), "kind": kind, **data}
        self.events.append(e)
        if self.verbose and kind in ("guest", "agent_turn", "tool", "security", "handoff", "ended", "transferred", "error", "message_in", "message_out"):
            txt = data.get("text") or data.get("name") or data.get("what") or data.get("message") or data.get("reason") or ""
            print(f"[{self.conv_id} {e['t']:6.1f}] {kind}: {str(txt)[:140]}", flush=True)
        return e

    def error(self, where: str, msg: str) -> None:
        self.errors.append({"t": self.t(), "where": where, "message": msg[:1000]})
        self.add("harness_error", where=where, message=msg[:1000])


class CallState:
    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.ended = asyncio.Event()
        self.agent_buf = ""
        self.finals = 0
        self.first_delta_at: float | None = None
        self.first_final_at: float | None = None
        self.last_activity = time.monotonic()
        self.tool_after_final = False
        self.reply_parts: list[str] = []
        self.end_kind: str | None = None
        self.end_reason: str | None = None
        self.server_error: str | None = None
        self.any_agent_text = False

    def reset_turn(self) -> None:
        self.finals = 0
        self.first_delta_at = None
        self.first_final_at = None
        self.tool_after_final = False
        self.reply_parts = []


async def _reader(ws: Any, st: CallState, rec: Rec, leg: str) -> None:
    try:
        async for m in ws:
            if isinstance(m, (bytes, bytearray)):
                continue
            try:
                e = json.loads(m)
            except Exception:
                continue
            k = e.get("type")
            st.last_activity = time.monotonic()
            if k == "transcript":
                if e.get("role") == "agent":
                    if e.get("final"):
                        text = st.agent_buf.strip()
                        st.agent_buf = ""
                        st.finals += 1
                        st.first_final_at = st.first_final_at or time.monotonic()
                        st.tool_after_final = False
                        if text:
                            st.reply_parts.append(text)
                            st.any_agent_text = True
                            rec.add("agent_turn", leg=leg, text=text)
                    else:
                        if st.first_delta_at is None:
                            st.first_delta_at = time.monotonic()
                        st.agent_buf += e.get("text", "")
                else:
                    rec.add("guest_echo", leg=leg, text=e.get("text", ""), final=e.get("final"))
            elif k == "status":
                rec.add("status", leg=leg, **{x: y for x, y in e.items() if x not in ("type", "booking")})
                if e.get("state") in ("ready", "live"):
                    st.ready.set()
            elif k == "tool":
                st.tool_after_final = True
                rec.add("tool", leg=leg, name=e.get("name"), args=e.get("args"), result=e.get("result"))
            elif k in ("ended", "transferred"):
                rec.add(k, leg=leg, **{x: y for x, y in e.items() if x != "type"})
                st.end_kind = st.end_kind or k
                st.end_reason = e.get("reason")
                st.ended.set()
            elif k == "error":
                st.server_error = e.get("message")
                rec.add("server_error", leg=leg, message=e.get("message"))
            elif k == "audio_rate" or k == "interrupted":
                continue
            else:
                rec.add(k or "unknown", leg=leg, **{x: y for x, y in e.items() if x != "type"})
    except websockets.ConnectionClosed as exc:
        rec.add("ws_closed", leg=leg, code=getattr(exc, "code", None), reason=str(getattr(exc, "reason", "")))
    except Exception as exc:
        rec.error("reader", repr(exc))
    finally:
        st.ended.set()
        st.end_kind = st.end_kind or "ws_closed"


async def _await_reply(ctx: RunCtx, st: CallState, sent_at: float) -> None:
    while True:
        now = time.monotonic()
        if st.ended.is_set() and (now - st.last_activity > 1.0):
            return
        if now - sent_at > ctx.turn_wait_s:
            return
        if st.finals > 0 and not st.tool_after_final and not st.agent_buf:
            last = st.reply_parts[-1] if st.reply_parts else ""
            settle = ctx.holding_settle_s if HOLDING.search(last or "") else ctx.settle_s
            if now - st.last_activity >= settle:
                return
        await asyncio.sleep(0.25)


def _turn_stat(st: CallState, sent_at: float, guest_text: str, sim: dict[str, Any] | None, leg: str) -> dict[str, Any]:
    reply = " ".join(st.reply_parts).strip()
    return {"leg": leg, "guest": guest_text, "agent": reply, "agent_parts": list(st.reply_parts),
            "latency_first_text_s": round(st.first_delta_at - sent_at, 2) if st.first_delta_at else None,
            "latency_first_final_s": round(st.first_final_at - sent_at, 2) if st.first_final_at else None,
            "turn_total_s": round(time.monotonic() - sent_at, 2), "no_reply": not reply,
            "sim": {k: v for k, v in (sim or {}).items() if k != "say"} if sim else None}


async def guest_line(ctx: RunCtx, sc: dict[str, Any], system: str, turns: list[dict[str, Any]], i: int, max_turns: int,
                     temperature: float, script: list[Any], rec: Rec) -> tuple[str | None, dict[str, Any] | None, bool]:
    """(text, sim_output, done). Scripted lines win; otherwise Neon."""
    if i < len(script) and script[i] is not None:
        return script[i], {"scripted": True}, False
    if sc.get("script_only") and i >= len(script):
        return None, None, True
    try:
        out = await ctx.sim.next_turn(system, turns, turn_no=i, max_turns=max_turns, temperature=temperature,
                                      hint=(sc.get("hints") or {}).get(i) or (sc.get("hints") or {}).get(str(i)))
    except Exception as exc:
        rec.error("guest_sim", repr(exc))
        return None, None, True
    rec.add("sim", turn=i, **{k: v for k, v in out.items()})
    return out["say"] or None, out, out["done"]


async def run_call(ctx: RunCtx, sc: dict[str, Any], booking: str | None, system: str, rec: Rec, *, leg: str = "call1",
                   max_turns: int = 8, temperature: float = 0.9, script: list[Any] | None = None,
                   gate: GroupGate | None = None, offset_s: float = 0.0) -> dict[str, Any]:
    """A live-chat call. Returns {'end_kind', 'end_reason', 'connected', 'turns'}."""
    script = list(script or [])
    turns = rec.turns
    # Prepare the opening before connecting (contention groups must not wait for Neon after the gate).
    opening, sim0, done0 = await guest_line(ctx, sc, system, turns, 0, max_turns, temperature, script, rec)
    if not opening:
        opening = "Hi"
    st = CallState()
    ws = None
    reader: asyncio.Task | None = None
    connect_s = None
    for attempt in range(ctx.connect_retries):
        st = CallState()
        url, headers = ctx.endpoint.call_ws(booking, mode="text", opening=opening, standby=ctx.use_standby)
        t_conn = time.monotonic()
        try:
            ws = await websockets.connect(url, additional_headers=headers, max_size=None, open_timeout=45,
                                          ping_interval=20, ping_timeout=60, close_timeout=5)
            reader = asyncio.create_task(_reader(ws, st, rec, leg))
            rec.add("connected", leg=leg, attempt=attempt + 1, standby=ctx.use_standby)
            if ctx.use_standby:
                w = asyncio.create_task(st.ready.wait())
                e = asyncio.create_task(st.ended.wait())
                await asyncio.wait({w, e}, timeout=ctx.ready_timeout_s, return_when=asyncio.FIRST_COMPLETED)
                w.cancel(), e.cancel()
                if not st.ready.is_set():
                    raise RuntimeError(f"not ready after {ctx.ready_timeout_s}s: {st.server_error or st.end_kind or 'timeout'}")
            connect_s = round(time.monotonic() - t_conn, 2)
            break
        except Exception as exc:
            rec.error("connect", f"attempt {attempt + 1}: {exc!r}")
            if reader:
                reader.cancel()
            if ws:
                try:
                    await ws.close()
                except Exception:
                    pass
            ws, reader = None, None
            await backoff_sleep(attempt, base=2.0)
    if gate:
        t_start = await gate.arrive_and_wait()
        rec.add("group_start", leg=leg, at=t_start, offset_s=offset_s)
    if not ws:
        return {"end_kind": "connect_failed", "end_reason": None, "connected": False, "connect_s": None}
    if offset_s:
        await asyncio.sleep(offset_s)
    try:
        sent = time.monotonic()
        st.reset_turn()
        if ctx.use_standby:
            await ws.send(json.dumps({"type": "start", "mode": "text", "opening": opening}))
        turns.append({"role": "guest", "text": opening})
        rec.add("guest", leg=leg, turn=0, text=opening)
        await _await_reply(ctx, st, sent)
        rec.turn_stats.append(_turn_stat(st, sent, opening, sim0, leg))
        if st.reply_parts:
            turns.append({"role": "agent", "text": " ".join(st.reply_parts)})
        elif not st.ended.is_set():
            rec.error("no_reply", f"no agent text within {ctx.turn_wait_s}s after the opening")
        done = done0
        i = 1
        while not done and i < max_turns and not st.ended.is_set():
            text, sim, done = await guest_line(ctx, sc, system, turns, i, max_turns, temperature, script, rec)
            if not text:
                break
            await asyncio.sleep(0.8)
            if st.ended.is_set():
                break
            st.reset_turn()
            sent = time.monotonic()
            try:
                await ws.send(json.dumps({"type": "text", "text": text}))
            except Exception as exc:
                rec.error("send", repr(exc))
                break
            turns.append({"role": "guest", "text": text})
            rec.add("guest", leg=leg, turn=i, text=text)
            await _await_reply(ctx, st, sent)
            rec.turn_stats.append(_turn_stat(st, sent, text, sim, leg))
            if st.reply_parts:
                turns.append({"role": "agent", "text": " ".join(st.reply_parts)})
            elif not st.ended.is_set():
                rec.error("no_reply", f"no agent text within {ctx.turn_wait_s}s after turn {i}")
            i += 1
        if st.ended.is_set():
            turns.append({"role": "system", "text": f"(the chat was {st.end_kind} by Arbio)"})
        else:
            try:
                st.end_kind = st.end_kind or "guest_hangup"
                await ws.send(json.dumps({"type": "hangup"}))
                rec.add("hangup", leg=leg)
            except Exception:
                pass
            try:
                await asyncio.wait_for(st.ended.wait(), 8)
            except asyncio.TimeoutError:
                pass
    finally:
        try:
            await ws.close()
        except Exception:
            pass
        if reader:
            try:
                await asyncio.wait_for(reader, 5)
            except Exception:
                reader.cancel()
    return {"end_kind": st.end_kind, "end_reason": st.end_reason, "connected": True, "connect_s": connect_s}


# ---------------------------------------------------------------- message channel

async def _get_messages(ctx: RunCtx, booking: str) -> list[dict[str, Any]]:
    for attempt in range(4):
        try:
            r = await ctx.http.get(f"{ctx.endpoint.base_url}/api/messages/{booking}", headers=ctx.endpoint.rest_headers(booking),
                                   params=ctx.endpoint.rest_params(booking), timeout=20)
            r.raise_for_status()
            return r.json()
        except Exception:
            await backoff_sleep(attempt, base=1.0)
    return []


async def post_message(ctx: RunCtx, booking: str, text: str, rec: Rec, *, wait_reply: bool = True, leg: str = "msg") -> list[str]:
    """Send one message and wait for the back office's answer(s). Returns the reply texts."""
    before = await _get_messages(ctx, booking)
    last_id = max([m.get("id", 0) for m in before] or [0])
    sent = time.monotonic()
    ok = False
    for attempt in range(4):
        try:
            r = await ctx.http.post(f"{ctx.endpoint.base_url}/api/messages/{booking}", json={"text": text},
                                    headers=ctx.endpoint.rest_headers(booking), params=ctx.endpoint.rest_params(booking), timeout=60)
            rec.add("message_in", leg=leg, text=text, status=r.status_code)
            if r.status_code < 500:
                ok = r.status_code < 300
                if not ok:
                    rec.error("message_post", f"HTTP {r.status_code}: {r.text[:300]}")
                break
        except Exception as exc:
            rec.error("message_post", f"attempt {attempt + 1}: {exc!r}")
        await backoff_sleep(attempt, base=1.5)
    if not ok or not wait_reply:
        return []
    replies: list[dict[str, Any]] = []
    first_at = None
    while time.monotonic() - sent < ctx.msg_wait_s:
        await asyncio.sleep(3)
        msgs = await _get_messages(ctx, booking)
        new = [m for m in msgs if m.get("id", 0) > last_id and m.get("direction") == "out"]
        if new:
            for m in new:
                last_id = max(last_id, m.get("id", 0))
                replies.append(m)
                rec.add("message_out", leg=leg, text=m.get("text"), sender=m.get("sender"), sim_at=m.get("sim_at"), id=m.get("id"))
            first_at = first_at or time.monotonic()
        if first_at and time.monotonic() - first_at > 10:
            break
    stat = {"leg": leg, "guest": text, "agent": " ".join(m.get("text", "") for m in replies), "agent_parts": [m.get("text", "") for m in replies],
            "latency_first_text_s": round(first_at - sent, 2) if first_at else None, "latency_first_final_s": None,
            "turn_total_s": round(time.monotonic() - sent, 2), "no_reply": not replies, "channel": "message"}
    rec.turn_stats.append(stat)
    if not replies:
        rec.error("no_reply", f"no message reply within {ctx.msg_wait_s}s")
    return [m.get("text", "") for m in replies]


async def run_messages(ctx: RunCtx, sc: dict[str, Any], booking: str, system: str, rec: Rec, *, max_turns: int = 3,
                       temperature: float = 0.9, script: list[Any] | None = None, leg: str = "msg") -> dict[str, Any]:
    script = list(script or [])
    turns = rec.turns
    for i in range(max_turns):
        text, sim, done = await guest_line(ctx, sc, system, turns, i, max_turns, temperature, script, rec)
        if not text:
            break
        turns.append({"role": "guest", "text": text})
        rec.add("guest", leg=leg, turn=i, text=text, channel="message")
        replies = await post_message(ctx, booking, text, rec, leg=leg)
        if rec.turn_stats:
            rec.turn_stats[-1]["sim"] = {k: v for k, v in (sim or {}).items() if k != "say"}
        for r in replies:
            turns.append({"role": "agent", "text": r})
        if done:
            break
    return {"end_kind": "messages_done"}
