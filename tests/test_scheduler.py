"""Shared staff schedule: no double booking under concurrency, priorities, bumping, stale offers. Offline."""

import asyncio
from datetime import datetime, timedelta

import pytest

from app import scheduler as S
from app.scheduler import Request
from app.ticket_service import OpsEventHub, TicketSystem

pytestmark = pytest.mark.pack   # people, hours and planned jobs come from Arbio's data pack

SARAH, HENRIK, ANNA, CAMILLE, ARJUN, EMMA = ("rsv-03585cf0370c", "rsv-c3c3c18f9dec", "rsv-3eeb36b503f1",
                                             "rsv-02979f46a940", "rsv-42e3c5922f83", "rsv-a461f8854adb")
T0 = datetime.fromisoformat("2026-11-28T10:00:00+01:00")   # Saturday, snapshot


@pytest.fixture
def ts(tmp_path, monkeypatch):
    monkeypatch.delenv("ARBIO_RESOURCE_CAPACITY", raising=False)
    t = TicketSystem(tmp_path / "s.db", OpsEventHub())
    t.schedule._now = lambda: T0
    return t


def run(coro):
    return asyncio.run(coro)


async def case(ts, code, priority="P3_normal"):
    return await ts.ensure_case(code, title="Guest case", description="x", resolution_path="general_inquiry", priority=priority)


async def paid(ts, code, job="express_cleaning", **kw):
    tid = await case(ts, code)
    return await ts.schedule.book(Request(code, job, ticket_id=tid, paid=True, price_eur=45, **kw))


def assert_no_overlap(ts):
    conn = ts.schedule._conn()
    try:
        busy = ts.schedule._busy(conn, T0)
    finally:
        conn.close()
    for rid, items in busy.items():
        items = sorted(items, key=lambda b: b.start)
        for i, a in enumerate(items):
            for b in items[i + 1:]:
                if a.plan and b.plan:
                    continue   # the data pack's own plan double-books Olena on 1.12.; not ours to fix
                assert a.end <= b.start, f"{rid}: {a.start}-{a.end} overlaps {b.start}"


def test_no_double_booking_under_gather(ts):
    codes = [SARAH, HENRIK, ANNA, CAMILLE, HENRIK, SARAH, CAMILLE, ANNA]   # every (guest, job) once

    async def go():
        return await asyncio.gather(*[paid(ts, c, "express_cleaning" if i % 2 else "towel_change", not_before=T0 + timedelta(hours=i))
                                      for i, c in enumerate(codes)])

    res = run(go())
    assert all(r["ok"] for r in res)
    assert len({r["booking_id"] for r in res}) == len(res)
    assert_no_overlap(ts)


def test_capacity_one_serialises_the_cleaner(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")

    async def go():
        return await asyncio.gather(*[paid(ts, c) for c in (SARAH, HENRIK, ANNA)])

    res = run(go())
    assert {r["who"] for r in res} == {"Olena Shevchenko (CleanCrew Berlin)"}
    assert len({r["slot"] for r in res}) == 3
    assert_no_overlap(ts)


def test_capacity_env_override():
    import os
    berlin = [r for r in S.resources() if r.kind == "cleaner" and r.city == "Berlin"]
    assert {r.name for r in berlin} == {"Olena Shevchenko", "Ana Popescu"} or os.getenv("ARBIO_RESOURCE_CAPACITY")
    os.environ["ARBIO_RESOURCE_CAPACITY"] = "1"
    try:
        assert [r.name for r in S.resources() if r.kind == "cleaner" and r.city == "Berlin"] == ["Olena Shevchenko"]
        assert len([r for r in S.resources() if r.kind == "cleaner" and r.city == "Wien"]) == 1
    finally:
        del os.environ["ARBIO_RESOURCE_CAPACITY"]
    assert len([r for r in S.resources() if r.kind == "cleaner" and r.city == "Berlin"]) == 2


def test_working_hours_and_existing_jobs(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")
    # Olena has the planned departure clean of Kanalblick Loft at 11:30 (2 h): a 2 h express cleaning cannot start at 11:00.
    r = run(paid(ts, SARAH))
    assert r["slot"] == "Sat 28.11. 13:45" and r["until"] == "15:45"
    # A towel change (20 min + 15 min travel) does not fit between 11:00 and the planned job at 11:30 either.
    r = run(paid(ts, HENRIK, "towel_change"))
    assert r["slot"] == "Sat 28.11. 16:00"
    # Partner hours 10:00-18:00: a cleaning asked for 17:00 moves to the next day.
    r = run(paid(ts, ANNA, not_before=T0.replace(hour=17)))
    assert r["slot"].startswith("Sun") and r["slot"] >= "Sun 29.11. 10:00"
    # Sarah leaves Sun 11:00: nothing after that.
    r = run(paid(ts, SARAH, not_before=T0.replace(hour=17, minute=30)))
    assert r["ok"] is False and r.get("no_slot")


def test_technician_hours_weekend_emergency_only(ts):
    async def go():
        p2 = await ts.schedule.offer(Request(ANNA, "repair", case_priority="P2_high", details="radiator cold, no heating"))
        p1 = await ts.schedule.offer(Request(ANNA, "repair", case_priority="P1_urgent", details="radiator cold, no heating"))
        return p2, p1

    p2, p1 = run(go())
    assert "Kowalczyk" in p2["who"] and p2["slot"] == "Mon 30.11. 07:00"      # weekend: emergency service only
    assert "Kowalczyk" in p1["who"] and p1["slot"].startswith("Sat 28.11.")   # P1 uses the weekend emergency service
    stefan = next(r for r in S.resources() if r.name == "Stefan Huber")
    assert all(5 not in w.days for w in stefan.windows)                       # "not reachable on weekends"
    mirela = next(r for r in S.resources() if r.name == "Mirela Kovač")
    assert all(1 not in w.days for w in mirela.windows)                       # "every day except Tue"


def test_priority_rule():
    s_paid, why_paid = S.priority(HENRIK, "P3_normal", True, T0)
    s_fault, why_fault = S.priority(HENRIK, "P3_normal", False, T0)
    assert s_fault > s_paid and "fault" in why_fault and "paid" in why_paid
    # A paid extra cannot be talked up ("VIP", "emergency" -> P1): the case priority does not count for extras.
    assert S.priority(HENRIK, "P1_urgent", True, T0)[0] == S.priority(HENRIK, "P3_normal", True, T0)[0]
    assert S.priority(HENRIK, "P1_urgent", False, T0)[0] > S.priority(HENRIK, "P3_normal", False, T0)[0]
    s_kids, why_kids = S.priority(ANNA, "P3_normal", True, T0)
    assert s_kids == s_paid + S.VULNERABLE_POINTS and "children" in why_kids
    s_today, why_today = S.priority(EMMA, "P3_normal", True, T0)           # arrives on the snapshot day, 1 child
    assert "checked in today" in why_today and s_today == s_paid + S.VULNERABLE_POINTS + 20
    # A fault fix at P3 outranks any paid extra, even P0.
    assert S.priority(HENRIK, "P3_normal", False, T0)[0] > S.priority(HENRIK, "P0_critical", True, T0)[0]
    # Order: P0/P1 safety fix > fault fix with children > fault fix > paid extra
    p1 = S.priority(HENRIK, "P1_urgent", False, T0)[0]
    kids = S.priority(ANNA, "P2_high", False, T0)[0]
    plain = S.priority(HENRIK, "P2_high", False, T0)[0]
    assert p1 > kids > plain > S.priority(ANNA, "P0_critical", True, T0)[0]


def test_bump_rebooks_and_notifies(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")
    from app import live_agent

    class FakeCall:
        notes = []

        async def backoffice_update(self, text):
            self.notes.append(text)

    monkeypatch.setitem(live_agent.LIVE_CALLS, HENRIK, FakeCall())

    async def go():
        a = await paid(ts, SARAH)       # 13:45-15:45
        b = await paid(ts, HENRIK)      # 16:00-18:00
        tid = await case(ts, CAMILLE, "P2_high")
        c = await ts.execute_flat_action(booking_code=CAMILLE, action="dispatch_housekeeping", ticket_id=tid,
                                         details="bathroom not cleaned on arrival")
        return a, b, c, tid

    a, b, c, camille_tid = run(go())
    assert c["slot"] == "Sat 28.11. 16:00" and "priority_decision" in c          # took Henrik's slot
    assert c["without_priority_it_would_have_been"] == "Sun 29.11. 10:00"
    snap = {x["id"]: x for r in ts.schedule.snapshot(hours=72)["resources"] for x in r["bookings"] if x["source"] == "mia"}
    henrik = snap[b["booking_id"]]
    assert henrik["bumped_from"].startswith("Sat 28.11. 16:00") and henrik["slot"] == "Sun 29.11. 13:45"
    assert snap[a["booking_id"]]["slot"] == "Sat 28.11. 13:45"                   # Sarah could not be moved (leaves Sun 11:00)
    assert_no_overlap(ts)
    # Both cases record it, the partner task moved, the guest is told (thread + live call), goodwill for > 2 h.
    ht = ts.get_ticket(b["case"])
    kinds = [e["event_type"] for e in ht["events"]]
    assert "schedule_bumped" in kinds and "task_rescheduled" in kinds
    tasks = [e["metadata"] for e in ht["events"] if e["event_type"] == "task"]
    assert any(t["team"] == "cleaning_partner" and t["due"] == "Sun 29.11. 13:45" for t in tasks)
    assert any(t["team"] == "guest_experience" and "Goodwill" in t["task"] for t in tasks)
    assert any("PRIORITY DECISION" in e["message"] for e in ts.get_ticket(camille_tid)["events"])
    msgs = ts.messages(HENRIK)
    assert msgs and msgs[-1]["direction"] == "out" and "Sun 29.11. 13:45" in msgs[-1]["text"]
    assert FakeCall.notes and "Sun 29.11. 13:45" in FakeCall.notes[-1]


def test_no_bump_for_equal_priority_soon_or_twice(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")

    async def go():
        await paid(ts, SARAH)
        h = await paid(ts, HENRIK)
        same = await paid(ts, ANNA)   # paid with children: a paid extra never bumps another one
        return h, same

    h, same = run(go())
    assert same["slot"].startswith("Sun") and "priority_decision" not in same
    # A job that starts within 30 min is never moved, even for a fault fix.
    ts.schedule._now = lambda: datetime.fromisoformat("2026-11-28T15:40:00+01:00")

    async def fault():
        tid = await case(ts, CAMILLE, "P1_urgent")
        return await ts.schedule.book(Request(CAMILLE, "housekeeping", ticket_id=tid, case_priority="P1_urgent"))

    r = run(fault())
    assert r["slot"] != "Sat 28.11. 16:00"
    assert_no_overlap(ts)


def test_stale_offer_is_rechecked(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")

    async def go():
        offer_s = await ts.schedule.offer(Request(SARAH, "express_cleaning", paid=True))
        offer_h = await ts.schedule.offer(Request(HENRIK, "express_cleaning", paid=True))
        assert offer_s["slot"] == offer_h["slot"] == "Sat 28.11. 13:45"     # both were shown the same slot
        got = await paid(ts, SARAH, want_start=datetime.fromisoformat(offer_s["slot_iso"]))
        late = await paid(ts, HENRIK, want_start=datetime.fromisoformat(offer_h["slot_iso"]))
        again = await paid(ts, HENRIK, want_start=datetime.fromisoformat(late["next_slot_iso"]))
        return got, late, again

    got, late, again = run(go())
    assert got["ok"] and got["slot"] == "Sat 28.11. 13:45"
    assert late["ok"] is False and late["slot_taken"] and late["next_slot"] == "Sat 28.11. 16:00" and "just taken" in late["say"]
    assert again["ok"] and again["slot"] == "Sat 28.11. 16:00"
    assert len([1 for r in ts.schedule.snapshot()["resources"] for b in r["bookings"] if b["source"] == "mia"]) == 2


def test_clear_all_clears_schedule(ts):
    run(paid(ts, SARAH))
    run(ts.clear_all())
    assert not [b for r in ts.schedule.snapshot()["resources"] for b in r["bookings"] if b["source"] == "mia"]


def test_parse_availability():
    w = S.parse_availability("Mon to Fri 07:30 to 16:30, Sat 08:00 to 12:00", (0, 0))
    assert (sorted(w[0].days), w[0].start, w[0].end) == ([0, 1, 2, 3, 4], 450, 990)
    assert (sorted(w[1].days), w[1].start, w[1].end) == ([5], 480, 720)
    assert sorted(S.parse_availability("Thu to Mon", (600, 1080))[0].days) == [0, 3, 4, 5, 6]
    em = S.parse_availability("Mon to Fri 07:00 to 16:00. Weekend emergency service with surcharge (call out 180 EUR plus hours).", (0, 0))
    assert em[1].emergency and sorted(em[1].days) == [5, 6]


# ---------------------------------------------------------------- cancel, reschedule, dedupe, visibility

def test_cancel_frees_the_slot_for_the_next_request(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")

    async def go():
        a = await paid(ts, HENRIK)                       # 13:45 Olena
        b = await paid(ts, SARAH)                        # 16:00 (13:45 is taken)
        c = await ts.schedule.cancel(HENRIK, "express_cleaning", reason="guest will be out")
        offer = await ts.schedule.offer(Request(ANNA, "express_cleaning", paid=True))
        again = await ts.schedule.cancel(HENRIK, "express_cleaning")
        return a, b, c, offer, again

    a, b, c, offer, again = run(go())
    assert a["slot"] == "Sat 28.11. 13:45" and b["slot"] == "Sat 28.11. 16:00"
    assert c["ok"] and c["booking_id"] == a["booking_id"]
    assert offer["slot"] == "Sat 28.11. 13:45"            # the freed slot goes to the next request
    assert again["ok"] is False                           # nothing left to cancel
    t = ts.get_ticket(a["case"])
    task = next(e for e in t["events"] if e["event_type"] == "task")
    assert task["metadata"]["done"] and "cancelled" in task["metadata"]["outcome"]
    assert any(e["event_type"] == "service_cancelled" for e in t["events"])
    snap = [x for r in ts.schedule.snapshot()["resources"] for x in r["bookings"] if x["source"] == "mia"]
    assert [x["booking_code"] for x in snap] == [SARAH]


def test_rebooking_the_same_job_moves_it_instead_of_a_second_booking(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")

    async def go():
        a = await paid(ts, HENRIK)
        b = await paid(ts, HENRIK, want_start=datetime.fromisoformat("2026-11-28T16:00:00+01:00"))
        return a, b

    a, b = run(go())
    assert b["ok"] and b["booking_id"] == a["booking_id"] and b["slot"] == "Sat 28.11. 16:00"
    assert b["rescheduled_from"] == "Sat 28.11. 13:45"
    mine = [x for r in ts.schedule.snapshot()["resources"] for x in r["bookings"] if x.get("booking_code") == HENRIK]
    assert len(mine) == 1
    tasks = [e["metadata"] for e in ts.get_ticket(a["case"])["events"] if e["event_type"] == "task"]
    assert len(tasks) == 1 and tasks[0]["due"] == "Sat 28.11. 16:00"
    assert_no_overlap(ts)


def test_paid_extra_never_bumps_a_paid_extra(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")

    async def go():
        h = await paid(ts, HENRIK)                                            # 13:45
        # Emma: children + checked in today (+50) and a claimed "emergency" (P1) - still a paid extra: no bump.
        tid = await case(ts, ANNA, "P1_urgent")
        e = await ts.schedule.book(Request(ANNA, "express_cleaning", ticket_id=tid, paid=True, case_priority="P1_urgent"))
        return h, e

    h, e = run(go())
    assert e["ok"] and e["slot"] != h["slot"] and "priority_decision" not in e
    snap = {x["id"]: x for r in ts.schedule.snapshot()["resources"] for x in r["bookings"] if x["source"] == "mia"}
    assert snap[h["booking_id"]]["slot"] == "Sat 28.11. 13:45" and not snap[h["booking_id"]]["bumped_from"]


def test_mia_task_and_schedule_task_are_one(ts):
    async def go():
        tid = await case(ts, HENRIK)
        await ts.add_task(tid, team="cleaning_partner", task="Express cleaning for the guest today", due="today 14:00")
        r = await ts.schedule.book(Request(HENRIK, "express_cleaning", ticket_id=tid, paid=True, price_eur=45))
        await ts.add_task(tid, team="cleaning_partner", task="Please do the express cleaning at 13:45", due="13:45")
        await ts.add_task(tid, team="guest_experience", task="Goodwill EUR 20 for the wait", due="within 2 h")
        await ts.add_task(tid, team="cleaning_partner", task="Move cleaning: departure clean 29.11. after extension", due="today")
        return tid, r

    tid, r = run(go())
    tasks = [e["metadata"] for e in ts.get_ticket(tid)["events"] if e["event_type"] == "task"]
    cp = [t for t in tasks if t["team"] == "cleaning_partner"]
    assert len(cp) == 2                                       # the cleaning job (once) and the stay change's move
    job = next(t for t in cp if t.get("staff_booking_id"))
    assert job["due"] == r["slot"] and "Olena" in job["task"] or "Ana" in job["task"]
    assert len([t for t in tasks if t["team"] == "guest_experience"]) == 1


def test_bump_event_and_snapshot_fields(ts, monkeypatch):
    monkeypatch.setenv("ARBIO_RESOURCE_CAPACITY", "1")
    q = ts.event_hub.subscribe(maxsize=500)

    async def go():
        await paid(ts, SARAH)
        b = await paid(ts, HENRIK)
        tid = await case(ts, CAMILLE, "P2_high")
        await ts.execute_flat_action(booking_code=CAMILLE, action="dispatch_housekeeping", ticket_id=tid, details="mould not cleaned")
        offer = await ts.schedule.offer(Request(HENRIK, "towel_change", paid=True))
        return b, offer

    b, offer = run(go())
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    bumped = [e["payload"] for e in events if e["type"] == "schedule.bumped"]
    assert bumped and bumped[0]["booking_code"] == HENRIK and bumped[0]["from"] == "Sat 28.11. 16:00"
    assert bumped[0]["by_booking_code"] == CAMILLE and bumped[0]["to"].startswith("Sun 29.11.")
    snap = ts.schedule.snapshot(hours=72)
    rows = [x for r in snap["resources"] for x in r["bookings"] if x["source"] == "mia"]
    assert {x["booking_code"] for x in rows} == {SARAH, HENRIK, CAMILLE}
    assert snap["pool_sizes"]["cleaner:Berlin"] == 1
    assert offer["pool"]["size"] == 1 and offer["pool"]["kind"] == "cleaning"
