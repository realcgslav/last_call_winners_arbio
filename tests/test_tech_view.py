"""The technical view (/tech): staff-only page, call telemetry on the ops hub (turns, tools, notes), the case worker's
model choice and timings, and the ClickHouse sink's batch report (no loop, no conversation text stored)."""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("ARBIO_DB_PATH", str(Path(tempfile.mkdtemp(prefix="arbio-tech-")) / "t.db"))
os.environ["CLICKHOUSE_HOST"] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import live_agent, main, security  # noqa: E402
from app.analytics import ClickHouseEventSink, sink_view  # noqa: E402
from app.case_worker import CaseWorker  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.live_agent import CallSession, telemetry_text  # noqa: E402
from app.ticket_service import OpsEventHub, TicketSystem  # noqa: E402

from tests.test_live_guards import FakeEngine, FakeSession, FakeWS  # noqa: E402

HENRIK = "rsv-c3c3c18f9dec"


@pytest.fixture
def ts(tmp_path):
    return TicketSystem(tmp_path / "t.db", OpsEventHub(), 75)


def session(ts, mode="voice"):
    c = CallSession(FakeWS(), get_settings(), ts, FakeEngine(), HENRIK, mode=mode)
    c.session = FakeSession()
    c.live_ok = True
    c.guest_language = "English"
    return c


def drain(q) -> list[dict]:
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# ---------------------------------------------------------------- page

def test_tech_page_is_staff_only():
    with TestClient(main.app, base_url="http://testserver") as c:
        r = c.get("/tech", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=/tech"
        assert c.get("/static/tech.html").status_code == 404          # only through its checked route
        r = c.get("/tech", headers={"Authorization": f"Bearer {security.STAFF_TOKEN}"})
        assert r.status_code == 200 and "Technical view" in r.text and "/ws/ops" in r.text


# ---------------------------------------------------------------- call telemetry

def test_guest_and_agent_turns_are_published_short_and_scrubbed(ts):
    c = session(ts)
    q = ts.event_hub.subscribe()

    async def no_decision(clip=None):
        return None
    c.decide = no_decision

    async def go():
        c.finish_guest_turn("My door code 4711 does not work, call me on +49 170 1234567. " + "x " * 200, with_audio=False)
        await asyncio.sleep(0.01)
        await c.deliver("final", "I am sending a locksmith now.")
        await asyncio.sleep(0.01)

    asyncio.run(go())
    ev = [e for e in drain(q) if e["type"] == "call.turn"]
    guest, agent = ev[0]["payload"], ev[1]["payload"]
    assert guest["role"] == "guest" and guest["call_id"] == c.call_id and guest["booking_code"] == HENRIK
    assert len(guest["text"]) <= live_agent.TELEMETRY_TEXT_MAX
    assert "4711" not in guest["text"] and "1234567" not in guest["text"]
    assert agent["role"] == "agent" and agent["text"] == "I am sending a locksmith now."
    assert isinstance(agent["first_audio_ms"], int) and agent["first_audio_ms"] >= 0


def test_tool_calls_publish_start_and_end_with_duration(ts):
    c = session(ts)
    q = ts.event_hub.subscribe()

    async def go():
        await c._one_call(SimpleNamespace(id="1", name="check_calendar", args={"days": 3}))

    asyncio.run(go())
    ev = [e["payload"] for e in drain(q) if e["type"] == "call.tool"]
    assert [e["phase"] for e in ev] == ["start", "end"]
    end = ev[1]
    assert end["name"] == "check_calendar" and isinstance(end["ms"], int) and end["ok"] in (True, False)
    assert isinstance(end["detail"], str) and len(end["detail"]) <= 90


def test_supervisor_notes_are_published_and_guests_never_get_telemetry(ts):
    c = session(ts)
    q = ts.event_hub.subscribe()
    asyncio.run(c.note("The guest is upset: acknowledge first.", kind="emotion"))
    ev = [e["payload"] for e in drain(q) if e["type"] == "call.note"]
    assert ev and ev[0]["kind"] == "emotion" and ev[0]["text"].startswith("The guest is upset")
    # telemetry goes only to the ops hub, never to the call's own (guest) socket
    assert not any(str(m.get("type", "")).startswith("call.") for m in c.ws.sent)


def test_telemetry_text_is_bounded():
    assert telemetry_text("a" * 500, None).endswith("…") and len(telemetry_text("a" * 500, None)) == 140
    assert "anna@" not in telemetry_text("write to anna@example.com", None)
    own = {"booking_code": HENRIK, "wifi_password": "Neukoelln2020"}
    assert "Neukoelln2020" not in telemetry_text("The wifi password is Neukoelln2020.", own)


# ---------------------------------------------------------------- case worker

def test_worker_reports_model_and_the_model_time_with_its_action(ts):
    w = CaseWorker(get_settings(), ts, FakeEngine())
    q = ts.event_hub.subscribe()

    async def go():
        await w.log(HENRIK, "model", "quick work -> gemini-4-hydrogen", model="gemini-4-hydrogen")
        w.model_ms[HENRIK] = 812
        await w.log(HENRIK, "reply", "Hi Henrik")
        await w.log(HENRIK, "task", "no model time left for this one")

    asyncio.run(go())
    ev = [e["payload"] for e in drain(q) if e["type"] == "worker.action"]
    assert ev[0]["model"] == "gemini-4-hydrogen"
    assert ev[1]["ms"] == 812 and "ms" not in ev[2]


# ---------------------------------------------------------------- ClickHouse sink

def test_sink_never_stores_its_own_report_or_conversation_text():
    assert sink_view({"type": "analytics.batch", "payload": {"rows": 3}}) is None
    turn = sink_view({"type": "call.turn", "payload": {"call_id": "c", "role": "guest", "text": "hello"}})
    assert "text" not in turn["payload"] and turn["payload"]["role"] == "guest"
    dec = {"type": "decision.evaluated", "payload": {"latency_ms": 300}}
    assert sink_view(dec) is dec


def test_sink_reports_each_batch_once():
    hub = OpsEventHub()
    stored = []
    store = SimpleNamespace(insert_events=lambda rows: stored.extend(rows))
    sink = ClickHouseEventSink(store, hub)
    q = hub.subscribe()

    async def go():
        await sink.flush([{"type": "call.turn", "payload": {"text": "hi"}}, {"type": "ticket.created", "payload": {}}])
        await sink.flush([{"type": "analytics.batch", "payload": {"rows": 2}}])   # its own report: nothing to insert

    asyncio.run(go())
    assert [e["type"] for e in stored] == ["call.turn", "ticket.created"] and "text" not in stored[0]["payload"]
    reports = [e for e in drain(q) if e["type"] == "analytics.batch"]
    assert len(reports) == 1 and reports[0]["payload"]["rows"] == 2


def test_ops_snapshot_lists_the_calls_already_running(monkeypatch):
    import json
    from app import live_agent as la
    fake = SimpleNamespace(call_id="call-x", mode="voice", booking={"booking_code": HENRIK, "guest_name": "Henrik",
                                                                     "smart_lock_pin": "4711"},
                           started=SimpleNamespace(is_set=lambda: True), closed=SimpleNamespace(is_set=lambda: False))
    monkeypatch.setattr(la, "ACTIVE_CALLS", [fake])
    with TestClient(main.app, base_url="http://testserver") as c:
        with c.websocket_connect(f"/ws/ops?token={security.STAFF_TOKEN}", headers={"origin": "http://testserver"}) as w:
            snap = json.loads(w.receive_text())
    assert snap["type"] == "snapshot"
    assert snap["payload"]["calls"] == [{"call_id": "call-x", "mode": "voice", "booking": {"booking_code": HENRIK, "guest_name": "Henrik"}}]
