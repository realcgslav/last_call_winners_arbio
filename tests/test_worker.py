"""Due-time parsing on the simulated clock (drives the case worker's chasing). Offline."""

from datetime import datetime

from app.case_worker import parse_due

T = datetime.fromisoformat("2026-11-28T10:00:00+01:00")  # Saturday


def test_relative_and_clock_times():
    assert parse_due("within 2 h", T).hour == 12
    assert parse_due("within 30 min", T).minute == 30
    assert parse_due("today 16:00", T).hour == 16
    assert parse_due("11:00", T).hour == 11


def test_dates_and_weekdays():
    d = parse_due("Mon 30.11. 09:00", T)
    assert (d.day, d.hour) == (30, 9)
    assert parse_due("Monday 08:00", T).day == 30
    assert parse_due("tomorrow 10:00", T).day == 29


def test_unknown_due_is_not_chased():
    assert parse_due("as soon as possible", T) is None


def test_quick_vs_serious_model_routing():
    from app.case_worker import MODEL_QUICK, MODEL_SERIOUS, pick_model
    assert pick_model({"kind": "task_overdue"}, None, None) == MODEL_QUICK
    assert pick_model({"kind": "guest_message"}, "ok", "P3_normal") == MODEL_QUICK
    assert pick_model({"kind": "guest_message"}, "heated", "P2_high") == MODEL_SERIOUS
    assert pick_model({"kind": "guest_message"}, "ok", "P1_urgent") == MODEL_SERIOUS
    assert pick_model({"kind": "phone_call"}, None, None) == MODEL_SERIOUS
    assert pick_model({"kind": "situation_start"}, None, None) == MODEL_SERIOUS
