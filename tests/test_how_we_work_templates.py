"""HOW_WE_WORK.md templates T1-T11 against Arbio's data pack: each test name starts with the template it checks.

The clock is the pack's snapshot (Saturday 28.11.2026, 10:00). Nothing reaches a model: Decision 1 is not needed for
the flows themselves (the live call's and the worker's gates are tested in test_live_guards / test_how_we_work_gates).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest

from app import arbio_data
from app.process import access, cleaning, compensation, emergency, items, moves, parking, repairs, stays
from app.ticket_service import OpsEventHub, TicketSystem

pytestmark = pytest.mark.pack

HENRIK, ANNA, SARAH = "rsv-c3c3c18f9dec", "rsv-3eeb36b503f1", "rsv-03585cf0370c"
T0 = datetime.fromisoformat("2026-11-28T10:00:00+01:00")


@pytest.fixture
def ts(tmp_path):
    t = TicketSystem(tmp_path / "t.db", OpsEventHub())
    t.schedule._now = lambda: T0
    return t


def run(coro):
    return asyncio.run(coro)


def case(ts, code, path="general_inquiry", priority="P2_high"):
    return run(ts.ensure_case(code, title="Case", description="x", resolution_path=path, priority=priority))


def tasks(ts, tid, team=None):
    return [e["metadata"] for e in ts.get_ticket(tid)["events"]
            if e["event_type"] == "task" and (team is None or e["metadata"]["team"] == team)]


def events(ts, tid, kind):
    return [e for e in ts.get_ticket(tid)["events"] if e["event_type"] == kind]


def free_flats(monkeypatch, *names):
    units = {u["resourceId"] for u in arbio_data._pack()["units"] if u["profile"]["name"] in names}
    real = arbio_data.unit_free
    monkeypatch.setattr(arbio_data, "unit_free", lambda uid, ci, co, ignore=None: uid in units or real(uid, ci, co, ignore))


# ---------------------------------------------------------------- T1-T3 stay changes

def test_T1_late_checkout_is_only_requested_until_the_partner_answers_then_the_cleaning_moves(ts):
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH)
    chk = arbio_data.check_stay_change(SARAH, "late_checkout", "13:00")
    req = run(stays.request(ts, b, tid, chk, T0, "test"))
    assert req["ok"] and "requested" in req["note"] and "No payment" in req["note"]
    assert any("Answer today, also if it is no" in t["task"] for t in tasks(ts, tid, "cleaning_partner"))
    assert stays.cleaning_overrides(ts) == {}                       # nothing moved before the partner's yes
    ans = run(stays.answer(ts, b, True, "fine", T0, "partner"))
    moved = stays.cleaning_overrides(ts)
    assert ans["approved"] and len(moved) == 1 and next(iter(moved.values()))["time"] == "13:00"
    busy = ts.schedule._busy(ts.schedule._conn(), T0)
    starts = [x.start for v in busy.values() for x in v if x.plan and "Balcony 21" in x.plan["flat"]]
    assert datetime.fromisoformat("2026-11-29T13:00:00+01:00") in starts   # the staff schedule sees the new time
    assert any("Payment link" in e["message"] for e in events(ts, tid, "stay_change"))


def test_T1_afternoon_late_checkout_without_an_arrival_blocks_the_day(ts):
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH)
    chk = arbio_data.check_stay_change(SARAH, "late_checkout", "14:00")
    assert chk["possible"] and not chk["next_guest_arrives"]
    run(stays.request(ts, b, tid, chk, T0, "test"))
    run(stays.answer(ts, b, True, "", T0, "partner"))
    assert any(t["task"].startswith("Block 2026-11-29") for t in tasks(ts, tid, "central_ops"))


def test_T1_no_answer_by_the_end_of_the_day_still_answers_the_guest_today(ts):
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH)
    run(stays.request(ts, b, tid, arbio_data.check_stay_change(SARAH, "late_checkout", "12:00"), T0, "test"))
    woken = []
    async def wake(code, ev):
        woken.append(ev["kind"])
    assert run(stays.tick(ts, SARAH, T0 + timedelta(hours=9), wake)) == ["unanswered"]
    assert woken == ["stay_change_unanswered"] and run(stays.tick(ts, SARAH, T0 + timedelta(hours=10), wake)) == []


def test_T2_ready_message_before_and_after_noon_and_never_with_a_planned_repair(ts, monkeypatch):
    emma = "rsv-a461f8854adb"   # arrives on the snapshot day
    assert stays.ready_message(ts, emma, T0) == "Good news: your flat is ready from 12:00 today."
    assert stays.ready_message(ts, emma, T0) is None                 # once
    ts2 = TicketSystem(ts.db_path.parent / "t2.db", OpsEventHub())
    assert "come now" in stays.ready_message(ts2, emma, T0.replace(hour=13))
    ts3 = TicketSystem(ts.db_path.parent / "t3.db", OpsEventHub())
    ts3.records.add("repair_job", emma, status="open")
    assert stays.ready_message(ts3, emma, T0) is None


def test_T2_early_checkin_price_is_a_setting_and_said_as_not_settled():
    chk = arbio_data.check_stay_change("rsv-a461f8854adb", "early_checkin", "13:00")
    assert "not settled" in chk["price_note"] and chk["price_eur"] == arbio_data.EXTRA_PRICES["early_checkin"]


def test_T3_extension_asks_central_ops_with_the_manual_fallback_and_removes_the_departure_cleaning(ts):
    arjun = "rsv-42e3c5922f83"   # S07: Top 3 is free until 2 December
    b, tid = ts.lookup_booking(arjun), case(ts, arjun)
    chk = arbio_data.check_stay_change(arjun, "extend", "2026-12-02")
    assert chk["possible"]
    run(stays.request(ts, b, tid, chk, T0, "test"))
    ops = " ".join(t["task"] for t in tasks(ts, tid, "central_ops"))
    assert "new booking by hand" in ops or "direct booking" in ops
    run(stays.answer(ts, b, True, "", T0, "partner"))
    change = next(iter(stays.cleaning_overrides(ts).values()))
    assert change["removed_original"] and change["date"] == "2026-12-02"


# ---------------------------------------------------------------- T4 parking

def test_T4_full_garage_says_so_and_names_the_nearest_other_parking(ts):
    c = parking.check(ts, ts.lookup_booking(SARAH), T0)
    assert c["free"] is False and "Parkzone" in c["nearest_other"]


def test_T4_hold_then_access_only_after_payment_reminder_then_release(ts, monkeypatch):
    monkeypatch.setattr(arbio_data, "unit_free", lambda *a, **k: True)
    b, tid = ts.lookup_booking(HENRIK), case(ts, HENRIK)
    held = run(parking.hold(ts, b, tid, T0, "test"))
    assert held["ok"] and "only after the payment" in events(ts, tid, "parking_hold")[0]["message"]
    assert not events(ts, tid, "parking_booked")
    sent = []
    async def send(code, text):
        sent.append(text)
    assert run(parking.tick(ts, HENRIK, T0 + parking.REMIND_AFTER, send)) == ["reminded"]
    assert run(parking.tick(ts, HENRIK, T0 + parking.RELEASE_AFTER, send)) == ["released"]
    assert run(parking.paid(ts, HENRIK, T0 + parking.RELEASE_AFTER))["ok"] is False   # released: no booking
    run(parking.hold(ts, b, tid, T0, "test"))
    assert run(parking.paid(ts, HENRIK, T0))["ok"] and "access instructions" in events(ts, tid, "parking_booked")[0]["message"]


# ---------------------------------------------------------------- T5 items

def test_T5_cot_from_the_flat_storage_is_a_free_partner_job(ts):
    b, tid = ts.lookup_booking(ANNA), case(ts, ANNA)
    r = run(items.request(ts, b, tid, "baby travel cot", "test"))
    assert r["ok"] and "Cupboard in the hallway" in r["on_record"]
    assert any("travel cot" in t["task"].lower() for t in tasks(ts, tid, "cleaning_partner"))


def test_T5_missing_essential_item_on_a_weekend_is_decided_by_guest_communication(ts):
    b, tid = ts.lookup_booking(ANNA), case(ts, ANNA)
    run(items.request(ts, b, tid, "towels", "test"))
    assert any("Essential item missing" in t["task"] for t in tasks(ts, tid, "guest_communication"))


# ---------------------------------------------------------------- T6 lockout

def test_T6_backup_key_opens_a_key_job_that_survives_closing_the_case(ts):
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH, "access_lockout", "P1_urgent")
    r = run(access.use_backup_key(ts, b, tid, "test"))
    assert r["ok"] and "bike room" in r["backup_key"] and "2580" not in str(r)
    run(ts.update_ticket_status(tid, status="resolved", note="guest inside"))
    key = [t for t in tasks(ts, tid, "cleaning_partner") if "backup key" in t["task"].lower()]
    assert key and not key[0]["done"]                                 # closing the lockout case keeps the key job
    assert run(access.key_returned(ts, b, "checked at cleaning", "partner"))["ok"]
    assert all(t["done"] for t in tasks(ts, tid, "cleaning_partner") if "backup key" in t["task"].lower())


def test_T6_no_way_in_calls_pm_on_call_and_holds_a_move_that_must_be_offered(ts, monkeypatch):
    free_flats(monkeypatch, "Lindenhof Garden Flat 02")
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH, "access_lockout", "P1_urgent")
    r = run(access.no_way_in(ts, b, tid, "lock offline, no backup", "test"))
    assert r["move_held"] == "Lindenhof Garden Flat 02" and "MUST be offered" in r["note"]
    assert any("locksmith" in t["task"] for t in tasks(ts, tid, "property_management"))
    run(moves.offer(ts, b, tid, "", "test"))
    refund = run(moves.decline(ts, b, tid, False, "test"))
    assert refund["refund"].startswith("full")                        # a no to the move: full refund
    assert ts.get_ticket(tid)["status"] != "resolved"                 # a refund alone does not close the case


def test_T6_child_locked_inside_is_a_danger_criterion():
    from app.decision_engine import DECISION_QUESTIONS
    assert "child" in DECISION_QUESTIONS["safety_or_uninhabitable"]["instructions"]


# ---------------------------------------------------------------- T7 / T8 repairs and wifi

def test_T7_remote_fix_must_be_tried_and_logged_first():
    assert repairs.missing_remote_try("")["needs_remote_try"]
    assert repairs.missing_remote_try("guest reset the boiler, F.28 again") is None


def test_T7_non_urgent_repair_is_after_departure_unless_the_guest_agrees_and_no_means_nobody_enters(ts):
    tid = case(ts, HENRIK, "utilities_maintenance", "P3_normal")
    later = run(ts.execute_flat_action(booking_code=HENRIK, action="dispatch_maintenance", ticket_id=tid,
                                       details="kitchen tap drips", case_priority="P3_normal", tried="closed the tap"))
    assert later["status"] == "after_departure" and ts.schedule.guest_bookings(HENRIK) == []
    no = run(ts.execute_flat_action(booking_code=HENRIK, action="dispatch_maintenance", ticket_id=tid, details="heating",
                                    case_priority="P1_urgent", tried="thermostat", guest_agrees_visit=False))
    assert no["status"] == "refused" and ts.schedule.guest_bookings(HENRIK) == []
    job = ts.records.latest("repair_job", HENRIK)
    assert job["data"]["visit"] == "refused" and job["data"]["type"] == "heating"
    assert any("nobody enters" in t["task"] for t in tasks(ts, tid, "property_management"))


def test_T7_urgent_repair_is_booked_announced_and_due_by_the_next_day(ts):
    tid = case(ts, ANNA, "utilities_maintenance", "P1_urgent")
    r = run(ts.execute_flat_action(booking_code=ANNA, action="dispatch_maintenance", ticket_id=tid, case_priority="P1_urgent",
                                   details="boiler F.28, no heating", tried="reset the boiler once"))
    assert r["status"] == "booked" and "announces the visit" in r["message"]
    job = ts.records.latest("repair_job", ANNA)
    assert job["due_at"].startswith("2026-11-29") and job["data"]["tried"] == "reset the boiler once"
    assert events(ts, tid, "remote_fix_tried")


def test_T7_over_budget_needs_owner_consent_via_pm_and_still_broken_reopens(ts):
    b, tid = ts.lookup_booking(ANNA), case(ts, ANNA, "utilities_maintenance", "P1_urgent")
    run(repairs.record_job(ts, b, tid, priority="P1_urgent", details="boiler", tried="reset", when="now", slot=None, actor="t"))
    r = run(repairs.report(ts, b, "fixed", repairs.budget_eur() + 100, "new boiler needed", T0, "PM"))
    assert r["status"] == "waiting_owner"
    assert any("Owner's written consent" in t["task"] and "Only Property Management" in t["task"] for t in tasks(ts, tid))
    run(repairs.report(ts, b, "fixed", 0, "", T0, "PM"))
    assert run(repairs.report(ts, b, "still_broken", 0, "cold again", T0, "guest"))["status"] == "reopened"
    assert events(ts, tid, "repair_reopened")


def test_T7_R6_nobody_contacts_the_owner_directly():
    from app.process.handover import is_owner
    assert is_owner("the owner Mr Aksoy") and is_owner("Eigentümerin") and not is_owner("Hausverwaltung")


def test_T8_wifi_is_more_urgent_for_a_guest_working_from_the_flat_for_three_nights_or_more():
    assert repairs.wifi_priority(HENRIK, "wifi down, router blinking", "P3_normal") == "P2_high"   # business, 5 nights
    assert repairs.wifi_priority(SARAH, "wifi down", "P3_normal") == "P3_normal"                 # leisure, 1 night
    from app.process.guide import TEMPLATES
    assert [s[:2] for s in TEMPLATES["wifi"].steps] == ["1)", "2)", "3)", "4)", "5)"]


# ---------------------------------------------------------------- T9 unclean flat

def test_T9_quick_clean_needs_a_time_and_neither_is_a_full_refund_for_guest_experience(ts):
    b, tid = ts.lookup_booking(ANNA), case(ts, ANNA, "cleanliness_housekeeping")
    assert run(cleaning.decision(ts, b, tid, "quick_clean", "", "partner"))["ok"] is False   # never wait without a time
    quick = run(cleaning.decision(ts, b, tid, "quick_clean", "14:00", "partner"))
    assert "café" in quick["note"] and "luggage" in quick["note"]
    run(cleaning.decision(ts, b, tid, "neither", "", "partner"))
    assert tasks(ts, tid, "finops") and any("full refund" in t["task"] for t in tasks(ts, tid, "guest_experience"))


def test_T9_dirty_on_arrival_asks_the_partner_to_decide_and_photograph(ts):
    emma = "rsv-a461f8854adb"
    b, tid = ts.lookup_booking(emma), case(ts, emma, "cleanliness_housekeeping")
    run(cleaning.ask_partner(ts, b, tid, "test"))
    assert any("take photos" in t["task"] and "quick clean" in t["task"] for t in tasks(ts, tid, "cleaning_partner"))


# ---------------------------------------------------------------- T10 moves

def test_T10_no_move_when_fixable_within_3h_and_usable(ts):
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH)
    r = run(moves.hold(ts, b, tid, {"flat": "x", "check_in": "2026-11-28", "check_out": "2026-11-29",
                                    "fixable_within_3h": True, "flat_usable": True, "reason": "wifi"}, "test"))
    assert r["move_not_needed"]


def test_T10_hold_before_offer_one_option_in_the_guides_order_then_every_team_gets_its_part(ts, monkeypatch):
    free_flats(monkeypatch, "Lindenhof Garden Flat 02", "Kanalblick Loft")
    b, tid = ts.lookup_booking(SARAH), case(ts, SARAH)
    assert run(moves.offer(ts, b, tid, "", "test"))["ok"] is False                    # nothing offered before a hold
    assert run(moves.confirm(ts, b, tid, "test"))["ok"] is False                      # nothing confirmed before an offer
    opts = arbio_data.alternatives(SARAH, "2026-11-28", "2026-11-29")["options"]
    assert [o["flat"] for o in opts][:2] == ["Lindenhof Garden Flat 02", "Kanalblick Loft"]   # same building first
    second = {"flat": "Kanalblick Loft", "check_in": "2026-11-28", "check_out": "2026-11-29",
              "fixable_within_3h": False, "flat_usable": False, "reason": "lockout"}
    assert run(moves.hold(ts, b, tid, second, "test"))["ok"] is False                 # Arbio's order: the closest first
    run(moves.hold(ts, b, tid, {**second, "flat": "Lindenhof Garden Flat 02"}, "test"))
    assert run(moves.offer(ts, b, tid, "", "test"))["offered"] == "Lindenhof Garden Flat 02"
    done = run(moves.confirm(ts, b, tid, "test"))
    assert done["moved_to"] == "Lindenhof Garden Flat 02" and "confirm" in done["note"]
    teams = {t["team"] for t in tasks(ts, tid)}
    assert {"central_ops", "property_management", "guest_communication"} <= teams
    assert any("BOTH flats" in t["task"] for t in tasks(ts, tid, "central_ops"))
    assert ts.get_ticket(tid)["status"] != "resolved"                                 # closes only on the guest's confirmation


def test_T10_downgrade_must_be_said(ts, monkeypatch):
    free_flats(monkeypatch, "Lindenhof Studio 11")
    b, tid = ts.lookup_booking(HENRIK), case(ts, HENRIK)
    held = run(moves.hold(ts, b, tid, {"flat": "Lindenhof Studio 11", "check_in": "2026-11-28", "check_out": "2026-12-03",
                                       "fixable_within_3h": False, "flat_usable": False, "reason": "x"}, "test"))
    assert held["ok"] and "studio" in held["downgrade"]
    assert run(moves.offer(ts, b, tid, "", "test"))["ok"] is False
    assert run(moves.offer(ts, b, tid, "a studio instead of an apartment", "test"))["ok"]


def test_T10_daily_double_booking_check_counts_only_both_paid():
    for d in moves.double_bookings("2026-11-28"):
        states = {r["resourceId"]: r["paymentState"] for r in arbio_data._pack()["reservations"]}
        assert all(states[x] == "paid" for x in d["bookings"])


# ---------------------------------------------------------------- T11 building emergency

def _emergency(ts, code=ANNA, now=T0):
    tid = case(ts, code, "building_emergency", "P1_urgent")
    return tid, run(ts.emergencies.report(code, tid, scope="building", danger=False, what="no heating in the house", now=now))


def test_T11_flat_only_goes_the_normal_repair_way(ts):
    tid = case(ts, ANNA, "utilities_maintenance")
    r = run(ts.emergencies.report(ANNA, tid, scope="flat", danger=False, what="radiator", now=T0))
    assert r["scope"] == "flat" and ts.emergencies.open_for(ANNA) is None


def test_T11_danger_calls_the_pm_lead_once(ts):
    tid = case(ts, ANNA, "safety_emergency", "P0_critical")
    assert run(ts.emergencies.call_pm_lead(ANNA, tid, "smell of gas", T0)) is True
    assert run(ts.emergencies.call_pm_lead(ANNA, tid, "smell of gas", T0)) is False
    assert any("Property Management lead on duty" in t["task"] for t in tasks(ts, tid, "property_management"))
    assert ts.get_ticket(tid)["priority"] == "P0_critical"


def test_T11_clocks_first_message_5_min_updates_30_call_again_15_lead_60(ts):
    _, r = _emergency(ts)
    assert r["first_message_by"].endswith("10:05")
    rec = ts.emergencies.open_for(ANNA)
    at = lambda m: emergency.due_actions(ts.emergencies.open_for(ANNA), T0 + timedelta(minutes=m))
    assert at(4) == [] and at(5) == ["first_message"] and "call_again" in at(15)
    ts.emergencies.guest_told(ANNA, T0 + timedelta(minutes=5))
    assert "update" not in at(34) and "update" in at(35)
    assert "lead_decides" in at(60)
    assert rec["data"]["night_shift"] is False


def test_T11_tick_wakes_the_worker_then_falls_back_to_a_fixed_update_and_tasks_the_lead(ts):
    tid, _ = _emergency(ts)
    woke, sent = [], []
    async def wake(code, ev):
        woke.append(ev["kind"])
    async def send(code, text):
        sent.append(text)
        ts.emergencies.guest_told(code, T0 + timedelta(minutes=10))
    run(ts.emergencies.tick(ANNA, T0 + timedelta(minutes=5), wake, send))
    assert woke == ["emergency_update"]
    run(ts.emergencies.tick(ANNA, T0 + timedelta(minutes=10), wake, send))
    assert sent and "update you again" in sent[0]
    run(ts.emergencies.tick(ANNA, T0 + timedelta(minutes=61), wake, send))
    assert any("after 60 minutes" in t["task"] for t in tasks(ts, tid, "property_management"))


def test_T11_end_of_the_night_shift_marks_and_hands_over(ts):
    night = datetime.fromisoformat("2026-11-28T23:30:00+01:00")
    tid, _ = _emergency(ts, now=night)
    async def nop(*a):
        return None
    run(ts.emergencies.tick(ANNA, night.replace(day=29, hour=7, minute=5), nop, nop))
    assert events(ts, tid, "emergency_update") and any("Night handover" in t["task"] for t in tasks(ts, tid, "property_management"))


def test_T11_nobody_from_arbio_touches_the_building_systems(ts):
    tid, _ = _emergency(ts)
    r = run(ts.execute_flat_action(booking_code=ANNA, action="dispatch_maintenance", ticket_id=tid, case_priority="P1_urgent",
                                   details="central heating boiler in the basement", tried="none: building system"))
    assert r["building_system"] and ts.schedule.guest_bookings(ANNA) == []


# ---------------------------------------------------------------- R5 compensation

def test_R5_amount_follows_severity_and_duration_never_a_review_threat():
    a = compensation.assess("major", 30, 120)
    assert a.amount_eur == 120 and a.nights_affected == 2
    assert compensation.assess("minor", 2, 120).amount_eur < a.amount_eur
    import inspect
    assert "review" not in inspect.signature(compensation.assess).parameters   # a threat is no input at all


def test_R5_who_approves_by_amount():
    assert compensation.approver(50) == "guest_communication"
    assert compensation.approver(compensation.gc_limit() + 1) == "guest_experience"
    assert compensation.approver(compensation.gx_limit() + 1) == "senior_and_finance"
    assert compensation.approval_teams("senior_and_finance") == ["guest_experience", "finops"]


def test_R5_approval_above_the_limit_on_a_weekend_is_due_monday(ts):
    tid = case(ts, ANNA)
    r = run(compensation.request_approval(ts, tid, 500, "cold night", 0))
    assert r["approver"] == "senior_and_finance" and r["answer_by"].startswith("Mon 30.11.")
    assert {t["team"] for t in tasks(ts, tid)} == {"guest_experience", "finops"}
