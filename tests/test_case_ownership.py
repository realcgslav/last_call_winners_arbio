"""A case id from one booking never lets another booking's conversation write to that case."""

import asyncio

import pytest

from app.ticket_service import OpsEventHub, TicketSystem


@pytest.fixture
def two(tmp_path):
    ts = TicketSystem(tmp_path / "own.db", OpsEventHub())
    a, b = [x["booking_code"] for x in ts.list_bookings() if x["booking_code"] != "UNVERIFIED-CALLER"][:2]
    tid = asyncio.run(ts.ensure_case(a, title="Heating", description="cold", resolution_path="utilities_maintenance"))
    return ts, a, b, tid


def test_owned_ticket_checks_the_booking(two):
    ts, a, b, tid = two
    assert ts.owned_ticket(tid, a) == tid and ts.owned_ticket(tid, a.upper()) == tid
    assert ts.owned_ticket(tid, b) is None and ts.owned_ticket(None, a) is None


def test_update_with_another_bookings_case_opens_a_new_case(two):
    ts, a, b, tid = two
    t = asyncio.run(ts.create_or_update_ticket(booking_code=b, title="Hijack", description="x", ticket_id=tid))
    assert t["id"] != tid and t["booking_code"] == b
    assert ts.get_ticket(tid)["title"] == "Heating"


def test_flat_action_never_lands_on_another_bookings_case(two):
    ts, a, b, tid = two
    before = len(ts.get_ticket(tid)["events"])
    r = asyncio.run(ts.execute_flat_action(booking_code=b, action="apply_goodwill_credit", ticket_id=tid, amount_eur=10))
    assert r["ok"]
    assert ts.get_ticket(tid)["credit_applied_eur"] == 0 and len(ts.get_ticket(tid)["events"]) == before
    assert ts.credit_total(b) == 10 and ts.credit_total(a) == 0


def test_escalation_with_another_bookings_case_escalates_only_ones_own(two):
    ts, a, b, tid = two
    t = asyncio.run(ts.escalate_ticket_to_human(booking_code=b, ticket_id=tid, reason="angry", handoff_summary="s"))
    assert t["id"] != tid and t["booking_code"] == b
    assert not ts.get_ticket(tid)["escalated_to_human"]
