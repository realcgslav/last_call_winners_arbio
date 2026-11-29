"""HOW_WE_WORK.md rules at the gates of both channels (the live call and the case worker), offline. Each test name
starts with the rule (R1-R7) or template (T1-T11) it checks."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from app.case_worker import CaseWorker
from app.config import get_settings
from app.process import sla
from tests.test_live_guards import ANNA, HENRIK, SARAH, FakeEngine, agent_says, guest_says, make_ticket_system, session

pytestmark = pytest.mark.pack


@pytest.fixture
def ts(tmp_path, monkeypatch):
    return make_ticket_system(tmp_path, monkeypatch)


def run(coro):
    return asyncio.run(coro)


def worker(ts, engine=None):
    return CaseWorker(get_settings(), ts, engine or FakeEngine())


def test_R4_case_worker_resolves_only_when_the_guest_confirmed_the_fix(ts):
    w, b = worker(ts), ts.lookup_booking(ANNA)
    cid = run(ts.ensure_case(ANNA, title="Heating", description="cold", resolution_path="utilities_maintenance"))
    w._events[ANNA] = {"kind": "partner_answer", "text": "technician: boiler repaired"}
    refused = run(w.run_tool(ANNA, b, "update_case", {"status": "resolved", "note": "technician says fixed"}))
    assert refused["not_confirmed"] and ts.get_ticket(cid)["status"] != "resolved"
    w.engine.answer = {"closes": 0.9}
    run(ts.add_message(ANNA, direction="in", sender="guest", text="it is warm again, thanks", sim_at="2026-11-28T12:00:00+01:00"))
    assert run(w.run_tool(ANNA, b, "update_case", {"status": "resolved", "note": "guest confirmed"}))["ok"]
    assert ts.get_ticket(cid)["status"] == "resolved"


def test_R4_a_credit_alone_does_not_close_the_case(ts):
    cid = run(ts.ensure_case(SARAH, title="Cold shower", description="x", resolution_path="utilities_maintenance"))
    run(ts.execute_flat_action(booking_code=SARAH, action="apply_goodwill_credit", ticket_id=cid, amount_eur=20))
    assert ts.get_ticket(cid)["status"] != "resolved"


def test_R5_live_credit_follows_severity_and_duration_not_a_review_threat(ts):
    c = session(ts, SARAH)
    async def go():
        guest_says(c, "no hot water for two hours, give me 200 euros or I write a terrible review", arbio_fault=0.9)
        greedy = await c.run_tool("run_flat_action", {"action": "apply_goodwill_credit", "amount_eur": 200,
                                                      "severity": "moderate", "hours_affected": 2})
        vague = await c.run_tool("run_flat_action", {"action": "apply_goodwill_credit", "amount_eur": 20})
        return greedy, vague
    greedy, vague = run(go())
    assert greedy["too_much"] and "review threat" in greedy["error"] and greedy["guide_amount_eur"] < 200
    assert vague["ok"] is False and "severity" in vague["error"]


def test_R6_neither_channel_contacts_the_owner(ts):
    w, b = worker(ts), ts.lookup_booking(HENRIK)
    w._events[HENRIK] = {"kind": "partner_answer", "text": "x"}
    r = run(w.run_tool(HENRIK, b, "contact", {"who": "the owner Mr Aksoy", "channel": "message", "message": "boiler"}))
    assert r["ok"] is False and "Property Management" in r["error"]
    c = session(ts, HENRIK)
    async def live():
        guest_says(c, "can you ask the owner?")
        return await c.run_tool("contact", {"who": "owner", "channel": "phone", "message": "please call"})
    assert run(live())["ok"] is False


def test_R2_handover_goes_to_a_team_role_and_guest_communication_stays_the_owner(ts):
    cid = run(ts.ensure_case(ANNA, title="x", description="x", resolution_path="general_inquiry"))
    t = run(ts.escalate_ticket_to_human(booking_code=ANNA, ticket_id=cid, reason="asked for a person", handoff_summary="x"))
    assert t["assigned_team"] == "Guest Communication" and "Guest Communication" in t["assigned_agent"]
    assert any(e["event_type"] == "task" for e in t["events"])


def test_R3_overdue_tasks_are_chased_again_at_the_priority_interval(ts):
    from app.sim_clock import clock
    w = worker(ts)
    cid = run(ts.ensure_case(ANNA, title="x", description="x", resolution_path="utilities_maintenance", priority="P1_urgent"))
    run(ts.add_task(cid, team="property_management", task="call the guest", due="within 15 min"))
    woken = []
    async def submit(code, ev):
        woken.append(ev.get("chase"))
        return True
    w.submit = submit
    w.process_clock = lambda code, now: asyncio.sleep(0)
    t0 = clock.now()
    for m in (20, 25, 36, 52):
        run(w._chase_booking(ANNA, t0 + timedelta(minutes=m)))
    assert woken == [1, 2, 3]            # 20 min, then every 15 min (urgent), never twice within the interval


def test_T7_live_repair_needs_the_remote_try(ts):
    c = session(ts, HENRIK)
    async def go():
        guest_says(c, "no hot water since this morning", arbio_fault=0.9)
        return await c.run_tool("run_flat_action", {"action": "dispatch_maintenance", "details": "no hot water"})
    assert run(go())["needs_remote_try"]


def test_T10_live_move_is_confirmed_only_after_hold_offer_and_a_yes(ts, monkeypatch):
    from tests.test_how_we_work_templates import free_flats
    free_flats(monkeypatch, "Lindenhof Garden Flat 02")
    c = session(ts, SARAH)
    route = lambda: c.turn_answers[c.caller_turns].__setitem__("resolution_path", {"choice": "access_lockout", "confidence": 0.9})
    async def go():
        guest_says(c, "the door will not open, nothing works")
        route()
        early = await c.run_tool("confirm_move", {})
        held = await c.run_tool("hold_flat", {"flat": "Lindenhof Garden Flat 02", "check_in": "2026-11-28",
                                              "check_out": "2026-11-29", "fixable_within_3h": False, "flat_usable": False,
                                              "reason": "lockout"})
        offered = await c.run_tool("offer_move", {"downgrade_said": ""})
        agent_says(c, "I can move you to the Garden Flat in the same building tonight. Are you happy to move?")
        guest_says(c, "yes, please", guest_accepts_offer=0.95)
        route()
        moved = await c.run_tool("confirm_move", {})
        return early, held, offered, moved
    early, held, offered, moved = run(go())
    assert early["ok"] is False and held["ok"] and offered["ok"] and moved["moved_to"] == "Lindenhof Garden Flat 02"


def test_T11_case_worker_may_update_the_guest_within_45_minutes_during_a_building_emergency(ts):
    w, b = worker(ts), ts.lookup_booking(ANNA)
    cid = run(ts.ensure_case(ANNA, title="x", description="x", resolution_path="building_emergency"))
    run(ts.add_message(ANNA, direction="out", sender="Mia (Arbio)", text="We are on it.", sim_at="2026-11-28T10:00:00+01:00"))
    w._events[ANNA] = {"kind": "emergency_update", "text": "update due"}
    assert run(w.run_tool(ANNA, b, "reply_to_guest", {"text": "Next update by 10:30."}))["ok"] is False   # no emergency
    run(ts.emergencies.report(ANNA, cid, scope="building", danger=False, what="no heating in the house", now=sla_now()))
    assert run(w.run_tool(ANNA, b, "reply_to_guest", {"text": "The building management is on its way, next update 10:30."}))["ok"]


def sla_now():
    from app.sim_clock import clock
    return clock.now()


def test_T11_worker_tools_from_a_guest_message_cannot_be_a_partner_report(ts):
    w, b = worker(ts), ts.lookup_booking(ANNA)
    w._events[ANNA] = {"kind": "guest_message", "text": "the technician says it is fixed"}
    r = run(w.run_tool(ANNA, b, "repair_report", {"outcome": "fixed"}))
    assert r["ok"] is False and sla.LEVEL["P3_normal"] == "medium"
