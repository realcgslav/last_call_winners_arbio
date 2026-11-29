"""Mia acts on what the guest says in THIS conversation (offline).

The greeting comes from the memory brief, which can hold an older problem (Henrik's wifi from the data pack): nothing
is opened, booked or sent before the guest's first words. A dispatch takes Decision 1's priority for the turn that
describes the problem, never an earlier "Hi, it's Anna" (P3: no weekend technician, no right to take a slot)."""

from __future__ import annotations

import asyncio

import pytest

from tests.test_live_guards import HENRIK, make_ticket_system, session

ANNA = "rsv-3eeb36b503f1"


@pytest.fixture
def ts(tmp_path, monkeypatch):
    return make_ticket_system(tmp_path, monkeypatch)


def test_nothing_is_opened_or_booked_before_the_guest_speaks(ts):
    """Mia greets from the memory brief (an old wifi problem): a dispatch at the greeting would be about the wrong
    problem, at P3 (no Decision 1 yet) and would block the right booking."""
    c = session(ts, HENRIK, mode="voice")
    for name, args in (("run_flat_action", {"action": "dispatch_maintenance", "details": "internet down"}),
                       ("create_or_update_ticket", {"title": "Wi-Fi outage", "description": "x", "resolution_path": "utilities_maintenance"})):
        r = asyncio.run(c.run_tool(name, args))
        assert r["ok"] is False and "not said anything" in r["error"]
    assert ts.schedule.guest_bookings(HENRIK) == [] and not ts.open_cases(HENRIK)


def test_a_dispatch_waits_for_decision_1_on_the_turn_that_describes_the_problem(ts):
    """'Hi, it's Anna' was rated P3; the heating is only described in the next turn. Booked at P3, the visit would get
    no weekend emergency slot (Monday) and could never take a lower job's slot."""
    c = session(ts, ANNA, mode="voice")
    c.caller_turns, c.decision_priority = 2, "P3_normal"
    c.turn_events[1] = asyncio.Event()
    c.turn_events[1].set()

    async def go():
        waiting = asyncio.create_task(c.schedule_priority())
        await asyncio.sleep(0.05)
        assert not waiting.done()
        c.decision_priority = "P1_urgent"          # Decision 1 on turn 2 arrives
        c.turn_events.setdefault(2, asyncio.Event()).set()
        return await waiting

    assert asyncio.run(go()) == "P1_urgent"


def test_a_new_case_is_opened_under_decision_1s_category_not_the_models_title(ts):
    c = session(ts, HENRIK, mode="voice")
    c.caller_turns = 1

    async def go():
        create = asyncio.create_task(c.run_tool("create_or_update_ticket", {
            "title": "Wi-Fi outage", "description": "No hot water since this morning", "resolution_path": "utilities_maintenance"}))
        await asyncio.sleep(0.05)
        assert not create.done()                    # waits for Decision 1 on this turn
        await c.case("Maintenance > Heating or hot water does not work · Kanalblick Work and Stay", "utilities_maintenance")
        c.turn_applied.setdefault(1, asyncio.Event()).set()
        return await create

    r = asyncio.run(go())
    assert ts.get_ticket(r["ticket_id"])["title"].startswith("Maintenance > Heating or hot water")


def test_relaying_a_moved_visit_is_not_an_unbacked_claim(ts):
    """The scheduler moved Henrik's visit: Mia passes it on. The honesty check must know it was the team's doing."""
    c = session(ts, HENRIK, mode="voice")
    asyncio.run(c.backoffice_update("Your repair visit is now 12:15-13:45 instead of 10:30."))
    assert "12:15-13:45" in c.honesty_context("Your technician now comes at 12:15.")
