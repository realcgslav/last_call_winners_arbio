"""The support dashboard's actions (priority, reassign, note, task done, live calls, take over) and the guest's
"My requests" view (guest-safe timeline, live over /ws/guest, in the guest's language). Offline: no model is called."""

from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app import main, security
from app.security import mint_guest_token
from app.ticket_service import guest_case, guest_timeline

ANNA, SARAH, HENRIK = "rsv-3eeb36b503f1", "rsv-03585cf0370c", "rsv-c3c3c18f9dec"
STAFF = {"Authorization": f"Bearer {security.STAFF_TOKEN}"}


def guest(code: str) -> dict:
    return {"X-Guest-Token": mint_guest_token(code)}


@pytest.fixture
def client():
    for lim in (security.REST_LIMIT, security.GUEST_LINKS, security.GUEST_MSG_MIN, security.GUEST_MSG_HOUR):
        lim.reset()
    with TestClient(main.app, base_url="http://testserver") as c:
        yield c


def run(coro):
    return asyncio.run(coro)


def henrik_case() -> str:
    """A case like the ones Mia leaves behind: a team task with vendor names, a booked technician, a bump, a handoff."""
    async def go():
        t = await main.tickets.create_or_update_ticket(booking_code=HENRIK, title="Maintenance > Heating does not work · Kanalblick",
                                                       description="cold flat", resolution_path="general_inquiry")
        tid = t["id"]
        await main.tickets.add_task(tid, team="property_management", task="Haustechnik Kowalczyk: radiator for Henrik Lund, Sarah Whitfield next",
                                    due="Sat 28.11. 16:00")
        await main.tickets.add_task(tid, team="guest_experience", task="Review needed: P(yes)=0.7 goodwill", due="today")
        await main.tickets.add_event(tid, actor="Arbio Ops Automation", event_type="action:dispatch_maintenance",
                                     message="Repair visit booked: Haustechnik Kowalczyk, Sat 28.11. 16:00-17:00",
                                     metadata={"status": "booked", "slot": "Sat 28.11. 16:00", "until": "17:00",
                                               "who": "Haustechnik Kowalczyk (Haustechnik Kowalczyk GmbH)", "resource_kind": "technician"})
        await main.tickets.add_event(tid, actor="Arbio staff schedule", event_type="schedule_bumped",
                                     message="moved for Sarah Whitfield's P1 job", metadata={"from": "2026-11-28T16:00:00+01:00",
                                                                                           "to": "2026-11-28T17:15:00+01:00"})
        await main.tickets.add_event(tid, actor="Human Support Agent", event_type="staff_note", message="Guest is a VIP, Sarah complained too")
        return tid
    return run(go())


# ---------------------------------------------------------------- guest-safe timeline

def test_guest_timeline_is_guest_safe_and_has_confirmation_cards():
    tid = henrik_case()
    t = main.tickets.get_ticket(tid)
    tl = guest_timeline(t["events"], "en")
    text = json.dumps(tl)
    for secret in ("Kowalczyk", "Sarah", "Whitfield", "P(yes)", "Review", "VIP", "P1"):
        assert secret not in text, secret
    kinds = [i["kind"] for i in tl]
    assert kinds[0] == "opened" and "visit" in kinds and "moved" in kinds and "team" in kinds
    visit = next(i for i in tl if i["kind"] == "visit")
    assert visit["card"] == {"label": "Technician booked", "value": "16:00", "detail": "today · 16:00–17:00 · Free of charge"}
    moved = next(i for i in tl if i["kind"] == "moved")
    assert moved["card"]["value"] == "17:15" and "urgent" in moved["card"]["detail"]
    team = next(i for i in tl if i["kind"] == "team")
    assert team["text"] == "Our maintenance team picked it up"


def test_guest_case_in_the_guests_language_with_a_readable_title():
    tid = henrik_case()
    c = guest_case(main.tickets.get_ticket(tid), "German")
    assert c["title"] == "Heizung" and c["status"] == "open"
    assert any(i["text"].startswith("Techniker gebucht") for i in c["timeline"])
    assert c["steps"] == [{"team": "property_management", "task": "Unser Technik-Team kümmert sich darum · heute bis 16:00",
                           "due": "Sat 28.11. 16:00"}]
    assert guest_case(main.tickets.get_ticket(tid), "pl")["title"] == "Ogrzewanie"
    for lang, word in (("pl", "Technik zarezerwowany"), ("fr", "Technicien réservé"), ("it", "Tecnico prenotato"), ("es", "Técnico reservado")):
        assert any(i["text"].startswith(word) for i in guest_case(main.tickets.get_ticket(tid), lang)["timeline"])


def test_handoff_and_stay_change_cards():
    code = ANNA if main.tickets.lookup_booking(ANNA) else "ARB-2026-4812"   # with or without the data pack

    async def go():
        t = await main.tickets.create_or_update_ticket(booking_code=code, title="Stay", description="x")
        await main.tickets.add_event(t["id"], actor="Arbio AI Voice Agent", event_type="stay_change", message="Booked",
                                     metadata={"kind": "extend", "new_departure": "2026-12-05 11:00", "price_eur": 240})
        e = await main.tickets.escalate_ticket_to_human(booking_code=code, ticket_id=t["id"], reason="angry guest",
                                                        handoff_summary="Caller: Anna, angry", priority="P1_urgent")
        return e
    e = run(go())
    tl = guest_timeline(e["events"], "en")
    stay = next(i for i in tl if i["kind"] == "stay")
    assert stay["card"]["value"] == "05.12." and "€240" in stay["card"]["detail"]
    assert guest_case(e, "de")["title"] == "Änderung Ihres Aufenthalts"
    hand = next(i for i in tl if i["kind"] == "handoff")
    assert hand["text"] == "A colleague from our support team took over" and "angry" not in json.dumps(tl)   # a team, not a name
    assert e["assigned_team"] == "Guest Communication" and "Guest Communication" in e["assigned_agent"]   # rule 2


# ---------------------------------------------------------------- staff actions

ACTIONS = [("/priority", {"priority": "P1_urgent"}), ("/assign", {"team": "Property Management"}), ("/note", {"text": "x"}),
           ("/tasks/1/done", {})]


@pytest.mark.parametrize("path,body", ACTIONS)
def test_console_actions_are_staff_only(client, path, body):
    assert client.post(f"/api/tickets/TKT-1050{path}", json=body).status_code == 401
    assert client.post(f"/api/tickets/TKT-1050{path}", json=body, headers=guest(HENRIK)).status_code == 401
    assert client.get("/api/calls", headers=guest(HENRIK)).status_code == 401
    assert client.post("/api/calls/x/takeover", json={}, headers=guest(HENRIK)).status_code == 401


@pytest.mark.pack
def test_priority_reassign_note_and_task_done(client):
    tid = henrik_case()
    r = client.post(f"/api/tickets/{tid}/priority", json={"priority": "P0_critical", "agent": "Lena"}, headers=STAFF)
    assert r.status_code == 200 and r.json()["priority"] == "P0_critical"
    r = client.post(f"/api/tickets/{tid}/priority", json={"priority": "P3_normal", "agent": "Lena"}, headers=STAFF)
    assert r.json()["priority"] == "P3_normal"          # a person may also lower it
    assert client.post(f"/api/tickets/{tid}/priority", json={"priority": "urgent!"}, headers=STAFF).status_code == 422
    r = client.post(f"/api/tickets/{tid}/assign", json={"team": "Property Management", "to": "Jonas Berg", "agent": "Lena"}, headers=STAFF)
    assert r.json()["assigned_team"] == "Property Management" and r.json()["assigned_agent"] == "Jonas Berg"
    assert client.post(f"/api/tickets/{tid}/assign", json={}, headers=STAFF).status_code == 422
    r = client.post(f"/api/tickets/{tid}/note", json={"text": "Door code 4711 is wrong, guest is a VIP", "agent": "Lena"}, headers=STAFF)
    note = [e for e in r.json()["events"] if e["event_type"] == "staff_note"][-1]
    assert "4711" not in note["message"] and note["actor"] == "Lena"
    task = next(e for e in r.json()["events"] if e["event_type"] == "task")
    r = client.post(f"/api/tickets/{tid}/tasks/{task['id']}/done", json={"outcome": "fixed"}, headers=STAFF)
    assert r.status_code == 200 and next(e for e in r.json()["events"] if e["id"] == task["id"])["metadata"]["done"] is True
    assert client.post(f"/api/tickets/{tid}/tasks/999999/done", json={}, headers=STAFF).status_code == 404
    assert client.post("/api/tickets/TKT-0/priority", json={"priority": "P1_urgent"}, headers=STAFF).status_code == 404
    # the guest sees a colleague on it, never the note, the person's surname or the priority
    view = client.get("/api/guest", headers=guest(HENRIK)).json()
    case = next(c for c in view["requests"] if c["id"] == tid)
    assert any(i["kind"] == "colleague" for i in case["timeline"])
    assert "VIP" not in json.dumps(view) and "Berg" not in json.dumps(view) and "P0" not in json.dumps(case)


@pytest.mark.pack
def test_live_calls_list_and_take_over(client):
    assert client.get("/api/calls", headers=STAFF).json() == []
    assert client.post("/api/calls/nope/takeover", json={"agent": "Lena"}, headers=STAFF).status_code == 404

    class Live:
        call_id, mode, started_at, ticket_id, escalated, last_level, last_path, opened_at = "c1", "voice", "t", None, False, "tense", None, 0.0
        booking = main.tickets.lookup_booking(HENRIK)
        transcript = [("guest", "My code 4711 fails, mail me at a@b.de"), ("agent", "I am on it.")]
        emotion_trail = [{"turn": 1, "label": "frustrated", "level": "tense"}]
        started, closed = asyncio.Event(), asyncio.Event()
        handed: list = []

        async def handoff(self, **kw):
            self.handed.append(kw)
            self.escalated = True
            t = await main.tickets.create_or_update_ticket(booking_code=HENRIK, title="x", description="y")
            return t
    c = Live()
    c.started.set()
    from app import live_agent
    live_agent.ACTIVE_CALLS.append(c)
    try:
        calls = client.get("/api/calls", headers=STAFF).json()
        assert calls[0]["call_id"] == "c1" and calls[0]["booking"]["guest_name"].startswith("Henrik")
        assert "4711" not in json.dumps(calls) and "a@b.de" not in json.dumps(calls)
        r = client.post("/api/calls/c1/takeover", json={"agent": "Lena"}, headers=STAFF)
        assert r.status_code == 200 and c.handed and "Lena" in c.handed[0]["reason"]
        assert client.post("/api/calls/c1/takeover", json={"agent": "Lena"}, headers=STAFF).status_code == 409
    finally:
        live_agent.ACTIVE_CALLS.remove(c)


# ---------------------------------------------------------------- the guest's live "My requests"

@pytest.mark.pack
def test_guest_feed_sends_own_cases_only_in_guest_wording(client):
    async def make(code):
        return await main.tickets.create_or_update_ticket(booking_code=code, title="Heating", description="x")
    with client.websocket_connect(f"/ws/guest?t={mint_guest_token(HENRIK)}&lang=pl") as w:
        run(make(SARAH))
        tid = run(make(HENRIK))["id"]
        ev = json.loads(w.receive_text())
    assert ev["type"] == "case" and ev["payload"]["id"] == tid
    assert ev["payload"]["timeline"][0]["text"] == "Mia przyjęła Twoje zgłoszenie"
    assert set(ev["payload"]) == {"id", "title", "status", "updated_at", "created_at", "human", "steps", "timeline"}


@pytest.mark.pack
def test_guest_view_language_and_unknown_language_falls_back(client):
    v = client.get("/api/guest?lang=fr", headers=guest(SARAH)).json()
    assert v["ui_language"] == "fr" and v["language"] == "en"
    assert client.get("/api/guest?lang=xx", headers=guest(SARAH)).json()["ui_language"] == "en"


def test_guest_feed_refuses_without_link(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/guest?lang=de") as w:
            w.receive_text()


@pytest.mark.pack
def test_T1_partner_answers_a_requested_stay_change_through_the_staff_endpoint(client, monkeypatch):
    # HOW_WE_WORK 1: the cleaning partner's yes moves the cleaning; then the case worker tells the guest.
    from app import arbio_data
    from app.process import stays
    submitted = []
    async def submit(code, ev):
        submitted.append(ev["kind"])
        return True
    monkeypatch.setattr(main.worker, "submit", submit)
    b = main.tickets.lookup_booking(SARAH)
    cid = run(main.tickets.ensure_case(SARAH, title="Late check-out", description="x", resolution_path="billing_refund_relocation"))
    from app.sim_clock import clock
    run(stays.request(main.tickets, b, cid, arbio_data.check_stay_change(SARAH, "late_checkout", "12:00"), clock.now(), "t"))
    assert client.post(f"/api/process/{SARAH}/stay-change", json={"approved": True}).status_code == 401
    r = client.post(f"/api/process/{SARAH}/stay-change", json={"approved": True, "agent": "CleanCrew"}, headers=STAFF)
    assert r.status_code == 200 and r.json()["approved"] and submitted == ["partner_answer"]
