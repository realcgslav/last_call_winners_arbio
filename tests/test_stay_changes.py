"""Stay-change engine against the Arbio data pack (S06, S07). Offline."""

from app import arbio_data as a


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
