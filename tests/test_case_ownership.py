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


def test_two_workers_on_one_database_never_lose_a_case(tmp_path):
    """Case numbers are taken inside the insert's write transaction: two processes (here two systems in two threads)
    creating cases at the same time each get their own number, and numbers keep counting past TKT-9999."""
    import threading

    db = tmp_path / "shared.db"
    workers = [TicketSystem(db, OpsEventHub()) for _ in range(2)]
    code = next(x["booking_code"] for x in workers[0].list_bookings() if x["booking_code"] != "UNVERIFIED-CALLER")
    made: list[str] = []

    def create(ts):
        for i in range(15):
            made.append(asyncio.run(ts.create_or_update_ticket(booking_code=code, title=f"c{i}", description="x"))["id"])

    threads = [threading.Thread(target=create, args=(ts,)) for ts in workers]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(made) == len(set(made)) == 30 == len(workers[0].booking_tickets(code, 100))

    with workers[0]._conn() as conn:
        conn.execute("UPDATE tickets SET id = 'TKT-9999' WHERE id = ?", (made[0],))
        conn.commit()
    ids = [asyncio.run(workers[1].create_or_update_ticket(booking_code=code, title="n", description="x"))["id"] for _ in range(2)]
    assert ids == ["TKT-10000", "TKT-10001"]


def test_a_case_for_an_unknown_booking_never_lands_on_a_real_booking(tmp_path):
    """create_or_update_ticket: a booking code that does not exist opens the case on the UNVERIFIED-CALLER placeholder,
    never on the first (or any) real booking."""
    ts = TicketSystem(tmp_path / "unknown.db", OpsEventHub())
    real = [b["booking_code"] for b in ts.list_bookings() if b["booking_code"] != "UNVERIFIED-CALLER"]
    before = {code: {t["id"] for t in ts.booking_tickets(code)} for code in real}   # the sample data seeds a few cases
    t = asyncio.run(ts.create_or_update_ticket(booking_code="rsv-000000000000", title="Locked out", description="x"))
    assert t["booking_code"] == "UNVERIFIED-CALLER"
    assert all({x["id"] for x in ts.booking_tickets(code)} == before[code] for code in real)
