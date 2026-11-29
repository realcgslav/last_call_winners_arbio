"""The weekend technician: same urgency, the family with a small child goes first.

Haustechnik Kowalczyk is Berlin's only heating and plumbing technician and works weekends as an emergency service
(P0/P1 only). Henrik (alone) gets the 10:30 visit for no hot water; Anna's boiler fails with a two year old in the
flat: she takes 10:30, Henrik moves to the next free time and is told. Two adults-only P1 jobs never bump each other."""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from app.ticket_service import OpsEventHub, TicketSystem

pytestmark = pytest.mark.pack

HENRIK, ANNA, SARAH = "rsv-c3c3c18f9dec", "rsv-3eeb36b503f1", "rsv-03585cf0370c"
T0 = datetime.fromisoformat("2026-11-28T10:00:00+01:00")   # Saturday, snapshot


@pytest.fixture
def ts(tmp_path):
    t = TicketSystem(tmp_path / "s.db", OpsEventHub())
    t.schedule._now = lambda: T0
    return t


async def repair(ts, code, details, priority="P1_urgent", agrees=None):
    tid = await ts.ensure_case(code, title="Repair", description=details, resolution_path="utilities_maintenance",
                               priority=priority)
    return await ts.execute_flat_action(booking_code=code, action="dispatch_maintenance", ticket_id=tid,
                                        details=details, case_priority=priority, guest_agrees_visit=agrees)


def test_child_in_a_cold_flat_takes_the_slot_of_the_same_fix_for_an_adult(ts):
    async def go():
        h = await repair(ts, HENRIK, "no hot water, the shower is ice cold")
        a = await repair(ts, ANNA, "boiler F.28 again, no heating, 15 degrees, son is two")
        return h, a

    h, a = asyncio.run(go())
    assert h["slot"] == "Sat 28.11. 10:30" and "Kowalczyk" in h["who"]
    assert a["slot"] == "Sat 28.11. 10:30" and "priority_decision" in a
    assert a["without_priority_it_would_have_been"] == "Sat 28.11. 12:15"
    moved = ts.schedule.guest_bookings(HENRIK)
    assert moved[0]["slot"] == "Sat 28.11. 12:15" and moved[0]["moved_from"].startswith("Sat 28.11. 10:30")
    assert "12:15" in ts.messages(HENRIK)[-1]["text"]


def test_same_urgency_without_children_is_first_come_first_served(ts):
    async def go():
        h = await repair(ts, HENRIK, "no hot water, the shower is ice cold")
        s = await repair(ts, SARAH, "the toilet is blocked, the only one in the flat")
        return h, s

    h, s = asyncio.run(go())
    assert h["slot"] == "Sat 28.11. 10:30" and s["slot"] == "Sat 28.11. 12:15" and "priority_decision" not in s


def test_a_non_urgent_repair_waits_for_monday_and_is_never_in_the_way(ts):
    async def go():
        tap = await repair(ts, HENRIK, "the kitchen tap drips", priority="P3_normal", agrees=True)   # guest wants it now
        a = await repair(ts, ANNA, "boiler F.28 again, no heating, 15 degrees, son is two")
        return tap, a

    tap, a = asyncio.run(go())
    assert tap["slot"].startswith("Mon 30.11.")                    # weekend emergency service: P0/P1 only
    assert a["slot"] == "Sat 28.11. 10:30" and "priority_decision" not in a


def test_a_second_repair_of_another_kind_is_its_own_visit(ts):
    """One booking per job and guest, but the plumber's visit is not the electrician's: a lamp does not move the
    hot water visit."""
    async def go():
        water = await repair(ts, HENRIK, "no hot water, the shower is ice cold")
        lamp = await repair(ts, HENRIK, "the desk lamp flickers, the socket sparks")
        return water, lamp

    water, lamp = asyncio.run(go())
    visits = {v["who"]: v["slot"] for v in ts.schedule.guest_bookings(HENRIK)}
    assert "Kowalczyk" in water["who"] and "ElektroBlitz" in lamp["who"]
    assert len(visits) == 2 and visits["Haustechnik Kowalczyk"] == "Sat 28.11. 10:30"
