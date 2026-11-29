"""Closing a guest's requests (offline): Mia lists what is open, closes exactly what the guest means after the guest
said so, the work behind it is cancelled, nothing re-opens it, and the next call knows it is closed."""

from __future__ import annotations

import asyncio

import pytest

from tests.test_live_guards import ARJUN, HENRIK, SARAH, guest_says, make_ticket_system, session

pytestmark = pytest.mark.pack   # every test here reads facts from Arbio's data pack


@pytest.fixture
def ts(tmp_path, monkeypatch):
    return make_ticket_system(tmp_path, monkeypatch)


async def open_case_with_work(ts, booking, title="Maintenance > Plumbing · tap"):
    tid = await ts.ensure_case(booking, title=title, description="tap drips", resolution_path="utilities_maintenance",
                               status="in_progress")
    await ts.add_task(tid, team="property_management", task="Send a technician for the dripping kitchen tap", due="today 16:00")
    return tid


def test_two_calls_a_closed_case_stays_closed_and_the_next_call_knows(ts):
    async def first_call():
        tid = await open_case_with_work(ts, ARJUN)
        earlier = session(ts, ARJUN, mode="voice")       # the call that reported the tap
        guest_says(earlier, "the kitchen tap drips")
        earlier.save_memory()
        c = session(ts, ARJUN, mode="voice")
        assert c.ticket_id == tid
        guest_says(c, "are all my requests solved?")
        listed = await c.run_tool("list_cases", {})
        guest_says(c, "that one is obsolete, I fixed the tap myself. Please close it.")
        refused = await c.run_tool("close_cases", {"case_ids": [tid], "reason": "no_longer_needed"})   # Decision 1 says no
        c.engine.answer = {"closes": 0.93}
        closed = await c.run_tool("close_cases", {"case_ids": [tid], "reason": "no_longer_needed", "summary": "guest fixed it"})
        # Mia notes it on the case in the same turn and Decision 1 still sees the tap in the conversation: no new case.
        note = await c.run_tool("create_or_update_ticket", {"title": "Tap", "description": "Guest fixed the tap",
                                                             "resolution_path": "utilities_maintenance"})
        guest_says(c, "great thanks bye")
        o = outcome_with_problem()
        async with c.decision_lock:
            await c.apply_decision(o, c.caller_turns)
        c.save_memory()
        return tid, listed, refused, closed, note

    tid, listed, refused, closed, note = asyncio.run(first_call())
    assert [x["case_id"] for x in listed["open_cases"]] == [tid] and listed["open_cases"][0]["open_tasks"]
    assert refused["ok"] is False and refused["not_confirmed"]
    assert closed["ok"] and closed["closed"][0]["case_id"] == tid and closed["still_open"] == []
    assert note["ok"] and "no case" in note["note"]
    t = ts.get_ticket(tid)
    assert t["status"] == "resolved" and ts.open_cases(ARJUN) == []
    assert all(e["metadata"].get("done") for e in t["events"] if e["event_type"] == "task")

    async def later_update():
        # A later note on the closed case (e.g. the case worker) never re-opens it.
        return await ts.create_or_update_ticket(booking_code=ARJUN, title="x", description="late note", ticket_id=tid)

    assert asyncio.run(later_update())["status"] == "resolved"

    second = session(ts, ARJUN, mode="voice")
    assert second.ticket_id is None
    brief = second.memory_brief()
    assert "Open Arbio cases" not in brief and f"case {tid} (now resolved)" in brief and f"closed at the guest's request: {tid}" in brief
    assert asyncio.run(second.run_tool("list_cases", {}))["open_cases"] == []


def outcome_with_problem():
    from tests.test_live_guards import outcome
    o = outcome(caller_described_problem=0.95)
    o.recommended_path = "utilities_maintenance"
    return o


def test_close_only_the_case_the_guest_means_or_all_and_never_someone_elses(ts):
    async def go():
        a = await open_case_with_work(ts, HENRIK, "Maintenance > Wifi · router")
        b = await ts.create_or_update_ticket(booking_code=HENRIK, title="Cleanliness > Towels", description="towels",
                                             resolution_path="cleanliness_housekeeping")
        other = await open_case_with_work(ts, SARAH)
        c = session(ts, HENRIK)
        c.engine.answer = {"closes": 0.9}
        guest_says(c, "the wifi works again, close that one")
        one = await c.run_tool("close_cases", {"case_ids": [a], "reason": "fixed"})
        foreign = await c.run_tool("close_cases", {"case_ids": [other], "reason": "fixed"})
        guest_says(c, "close everything else too")
        rest = await c.run_tool("close_cases", {"case_ids": ["all"], "reason": "no_longer_needed"})
        return a, b["id"], other, one, foreign, rest

    a, b, other, one, foreign, rest = asyncio.run(go())
    assert [x["case_id"] for x in one["closed"]] == [a] and [x["case_id"] for x in one["still_open"]] == [b]
    assert foreign["ok"] is False and ts.get_ticket(other)["status"] != "resolved"
    assert [x["case_id"] for x in rest["closed"]] == [b] and ts.open_cases(HENRIK) == []


def test_closing_a_case_cancels_its_staff_visit(ts):
    c = session(ts, HENRIK)

    async def go():
        guest_says(c, "the desk lamp flickers and the tap drips", arbio_fault=0.9)
        booked = await c.run_tool("run_flat_action", {"action": "dispatch_maintenance", "details": "dripping tap",
                                                     "tried": "checked the tap is closed", "guest_agrees_visit": True})
        c.engine.answer = {"closes": 0.9}
        guest_says(c, "forget it, it stopped, close it")
        closed = await c.run_tool("close_cases", {"case_ids": ["all"], "reason": "fixed"})
        return booked, closed

    booked, closed = asyncio.run(go())
    assert booked["ok"] and closed["ok"] and closed["visits_cancelled"]
    assert ts.schedule.guest_bookings(HENRIK) == []      # the technician's time is free again
