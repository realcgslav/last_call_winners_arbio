"""Stay-change engine against the Arbio data pack (S06, S07). Offline."""

import pytest

from app import arbio_data as a

pytestmark = pytest.mark.pack   # every test here reads facts from Arbio's data pack


def test_late_checkout_limited_by_next_arrival_and_cleaning_time():
    # S06: Hoffmann want 13:00; next family arrives 15:00 and Family 7 needs 3 h of cleaning
    r = a.check_stay_change("rsv-20f03ee86992", "late_checkout", "13:00")
    assert r["possible"] is False and r["latest_possible"] == "12:00" and r["price_eur"] == 30
    assert a.check_stay_change("rsv-20f03ee86992", "late_checkout", "12:00")["possible"] is True


def test_early_checkin_needs_previous_guest_out_and_cleaning_done():
    # S06: Berger want 09:00; previous guests leave 10:00 + 3 h cleaning
    r = a.check_stay_change("rsv-a461f8854adb", "early_checkin", "09:00")
    assert r["possible"] is False and r["earliest_possible"] == "13:00"


def test_extension_blocked_by_next_booking_offers_the_free_part():
    # S07: Arjun wants until 7 Dec; Top 3 is booked again from 2 Dec
    r = a.check_stay_change("rsv-42e3c5922f83", "extend", "2026-12-07")
    assert r["possible"] is False and r["possible_until"] == "2026-12-02"
    ok = a.check_stay_change("rsv-42e3c5922f83", "extend", "2026-12-02")
    assert ok["possible"] is True and ok["extra_nights"] == 2 and ok["price_eur"] == 258
    assert "Fennwick" in ok["invoice_to"]


def test_building_problem_is_visible():
    # S04: Sarah's cold shower is the front building's central heating, run by the building management
    w = a.wider_problem("rsv-03585cf0370c", "no hot water, radiators cold")
    assert any("central gas heating" in n for n in w["building_notes"])
    assert any("Heizung" in m["subject"] for m in w["ops_mailbox_mentions"])


def test_stay_phase():
    assert a.stay_phase("rsv-c92d03396d99") == "past"        # Katrin Gruber, Stadtbahn Studio 2.-8.11.
    assert a.stay_phase("rsv-3eeb36b503f1") == "in_house"    # Anna, Lindenhof Loft 31
    assert a.stay_phase("rsv-a461f8854adb") == "in_house"    # Emma Berger arrives on the snapshot day


def test_services_follow_partner_hours_and_stay():
    r = a.check_service("rsv-3eeb36b503f1", "towel_change")   # 3 guests, CleanCrew Berlin 10-18
    assert r["possible"] and r["quantity"] == 3 and r["price_eur"] == 45 and r["slot"].endswith("11:00")
    assert a.check_service("rsv-3eeb36b503f1", "express_cleaning", preferred_time="17:30")["slot"].startswith("Sun")
    assert a.check_service("rsv-c92d03396d99", "express_cleaning")["possible"] is False   # stay already over


def test_no_flat_actions_for_past_guests():
    from app.live_agent import CallSession
    s = CallSession.__new__(CallSession)
    s.booking = {"booking_code": "rsv-c92d03396d99", "guest_name": "Katrin Gruber", "check_out": "2026-11-08 10:00"}
    s.ticket_id = None
    assert s.stay_guard("run_flat_action", {"action": "dispatch_housekeeping"})["ok"] is False
    assert s.stay_guard("book_service", {"kind": "express_cleaning"})["ok"] is False
    assert s.stay_guard("recall", {}) is None   # history, invoices, compensation stay possible
