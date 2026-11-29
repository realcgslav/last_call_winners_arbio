"""HOW_WE_WORK.md general rules R1-R7: the guide as data reaches Mia, and the time rules (R3, R7) in code. Offline."""

from __future__ import annotations

import asyncio
from datetime import datetime

from app.call.prompt import system_prompt
from app.playbooks import PLAYBOOKS
from app.process import guide, sla
from app.ticket_service import OpsEventHub, TicketSystem

SAT_10 = datetime.fromisoformat("2026-11-28T10:00:00+01:00")
MON_10 = datetime.fromisoformat("2026-11-30T10:00:00+01:00")
TUE_14 = datetime.fromisoformat("2026-12-01T14:00:00+01:00")


def test_guide_has_all_seven_rules_and_eleven_templates():
    assert [r for r, _ in guide.RULES] == [f"R{i}" for i in range(1, 8)]
    assert sorted(t.number for t in guide.TEMPLATES.values()) == list(range(1, 12))
    covered = {t for p in PLAYBOOKS.values() for t in p.templates}
    assert covered == set(guide.TEMPLATES)                       # every template is reachable from a routed type


def test_rules_reach_the_live_prompt():
    p = system_prompt(None, 75)
    for _, text in guide.RULES:
        assert text in p


def test_template_brief_is_rendered_from_the_guide():
    b = guide.brief("lockout")
    assert "Arbio process 6" in b and "use_backup_key" in b and "112" in b
    assert "Not settled" in guide.brief("early_checkin")


def test_pick_template_prefers_a_confident_decision_and_falls_back_to_the_type():
    assert guide.pick_template("billing_refund_relocation", {"process_template": {"choice": "parking", "confidence": 0.8}}) == "parking"
    assert guide.pick_template("access_lockout", {"process_template": {"choice": "parking", "confidence": 0.2}}) == "lockout"


def test_R3_urgent_is_at_once_high_two_hours():
    assert sla.sla_due("P1_urgent", TUE_14) == datetime.fromisoformat("2026-12-01T14:15:00+01:00")
    assert sla.sla_due("P0_critical", TUE_14) == datetime.fromisoformat("2026-12-01T14:05:00+01:00")
    assert sla.sla_due("P2_high", TUE_14) == datetime.fromisoformat("2026-12-01T16:00:00+01:00")


def test_R3_medium_same_working_day_low_24h():
    assert sla.sla_due("P3_normal", TUE_14) == datetime.fromisoformat("2026-12-01T23:00:00+01:00")
    assert sla.sla_due("P4_low", TUE_14) == datetime.fromisoformat("2026-12-02T14:00:00+01:00")
    night = datetime.fromisoformat("2026-12-01T23:30:00+01:00")
    assert sla.sla_due("P3_normal", night).date().isoformat() == "2026-12-02"     # the next working day


def test_R3_priority_change_recomputes_the_case_sla(tmp_path):
    ts = TicketSystem(tmp_path / "s.db", OpsEventHub())
    async def go():
        t = await ts.create_or_update_ticket(booking_code="ARB-2026-4812", title="Wifi", description="slow",
                                             resolution_path="utilities_maintenance", priority="P4_low")
        raised = await ts.raise_priority(t["id"], "P1_urgent", "child affected")
        return t, raised
    t, raised = asyncio.run(go())
    assert t["sla_minutes"] >= 24 * 60 and raised["sla_minutes"] <= 16


def test_R7_mon_fri_team_never_gets_a_weekend_deadline():
    due = sla.sla_due("P2_high", SAT_10, "guest_experience")
    assert due == datetime.fromisoformat("2026-11-30T11:00:00+01:00")              # Monday 09:00 + 2 h
    assert sla.task_due("finops", "P2_high", SAT_10).startswith("Mon 30.11.")


def test_R7_property_management_on_call_only_for_emergencies_on_weekends():
    assert sla.sla_due("P1_urgent", SAT_10, "property_management") == datetime.fromisoformat("2026-11-28T10:15:00+01:00")
    assert sla.sla_due("P3_normal", SAT_10, "property_management").date().isoformat() == "2026-11-30"


def test_R7_weekend_decisions_go_to_guest_communication():
    assert sla.weekend_decider(SAT_10) == "guest_communication"
    assert sla.weekend_decider(MON_10) == "guest_experience"
    assert "Monday" in sla.night_promise(SAT_10)
