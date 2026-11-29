"""Something in the flat is broken (HOW_WE_WORK.md template 7) and the wifi (template 8).

    1  a remote fix is tried first and written down: Mia's dispatch needs `tried` (logged on the case)
    2  the repair job: closest standard type (the scheduler's skill), a short description, the priority and a due
       date: urgent by the end of the next day, less urgent after the guest leaves unless the guest agrees to a visit
    3  Property Management decides fix / postpone / replace within the budget (a task with the budget); the
       technician reports to Property Management and promises the guest no dates or money
    4  visits during a stay are announced (the guest hears the booked time); if the guest says no, nobody enters
    5  over budget or a change to the flat: the owner's written consent, through Property Management only
    6  Property Management checks and closes the job; the guest is asked whether it is fixed; still broken = reopened
Wifi: more urgent for guests who work from the flat and stay three nights or more (at least P2_high).
The budget is a setting (ARBIO_REPAIR_BUDGET_EUR, default 250 EUR): an assumption, the guide leaves amounts out.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta
from typing import Any

from app import arbio_data
from app.process import sla
from app.sim_clock import clock

WIFI_RE = re.compile(r"wifi|wi-fi|wlan|internet|router", re.I)


def budget_eur() -> int:
    return int(os.getenv("ARBIO_REPAIR_BUDGET_EUR", "250"))


def missing_remote_try(tried: str | None) -> dict[str, Any] | None:
    if (tried or "").strip():
        return None
    return {"ok": False, "needs_remote_try": True, "error": (
        "Arbio process 7, step 1: try one safe remote fix with the guest first and pass what you tried in `tried` (or "
        "why no safe remote step exists, e.g. a boiler error that needs a technician).")}


def wifi_priority(booking_code: str, details: str, priority: str) -> str:
    """Template 8: a guest who works from the flat and stays three nights or more gets at least high priority."""
    if not WIFI_RE.search(details or "") or not booking_code.startswith("rsv-"):
        return priority
    stay = arbio_data.stay_info(booking_code)
    works = "business" in str(stay.get("purpose") or "").lower() or "work" in str(stay.get("purpose") or "").lower()
    if works and (stay.get("nights_left") or 0) >= 3 and sla.RANK[sla.normalise(priority)] < sla.RANK["P2_high"]:
        return "P2_high"
    return priority


def visit(priority: str, guest_agrees: bool | None) -> str:
    """now | after_departure | refused: whether a technician may come during the stay."""
    if guest_agrees is False:
        return "refused"
    if guest_agrees or priority in sla.URGENT:
        return "now"
    return "after_departure"


def due_by(priority: str, booking_code: str, now: datetime) -> str:
    """The job's due date: urgent by the end of the next day, less urgent after the guest leaves."""
    if priority in sla.URGENT:
        return (now + timedelta(days=1)).replace(hour=23, minute=0).isoformat()
    r = arbio_data._reservation(booking_code) if booking_code.startswith("rsv-") else None
    dep = r["departureDate"] if r else (now + timedelta(days=1)).date().isoformat()
    return f"{dep}T{(r or {}).get('checkOutTime') or '11:00'}:00+01:00"


async def record_job(tickets: Any, booking: dict[str, Any], ticket_id: str, *, priority: str, details: str, tried: str,
                     when: str, slot: str | None, actor: str) -> dict[str, Any]:
    """The repair job (type, description, priority, due date, consent) and Property Management's decision task."""
    from app.scheduler import detect_skill
    now = clock.now()
    rec = tickets.records.add("repair_job", booking["booking_code"], ticket_id=ticket_id, status="open",
                              due_at=due_by(priority, booking["booking_code"], now), data={
                                  "type": detect_skill(details), "description": details[:200], "priority": priority,
                                  "tried": tried[:200], "visit": when, "slot": slot, "budget_eur": budget_eur()})
    if tried:
        await tickets.add_event(ticket_id, actor=actor, event_type="remote_fix_tried", message=f"Tried remotely: {tried[:200]}")
    await tickets.add_task(ticket_id, team="property_management", due=sla.task_due("property_management", priority, now), actor=actor,
                           task=f"Repair job ({rec['data']['type']}): {details[:120]}. Decide fix, postpone or replace within "
                                f"EUR {budget_eur()}; over budget or a change to the flat needs the owner's written consent "
                                "first. Technician reports back to you and promises the guest no dates or money."
                                + (" Guest said NO to a visit during the stay: nobody enters." if when == "refused" else
                                   " Planned after the guest leaves." if when == "after_departure" else ""))
    return rec


async def report(tickets: Any, booking: dict[str, Any], outcome: str, cost_eur: int, note: str, now: datetime,
                 actor: str) -> dict[str, Any]:
    """Steps 3, 5, 6: what the technician / Property Management reported about the job."""
    rec = tickets.records.latest("repair_job", booking["booking_code"], status=("open", "waiting_owner", "done"))
    if not rec:
        return {"ok": False, "error": "No repair job for this guest."}
    tid, d = rec["ticket_id"], rec["data"]
    if outcome in ("over_budget", "change_to_flat") or (cost_eur and cost_eur > d.get("budget_eur", budget_eur())):
        tickets.records.update(rec["id"], status="waiting_owner", cost_eur=cost_eur)
        await tickets.add_task(tid, team="property_management", due=sla.task_due("property_management", "P2_high", now), actor=actor,
                               task=f"Owner's written consent needed before the repair ({d['description'][:80]}): "
                                    f"{'EUR ' + str(cost_eur) + ' is over the budget' if cost_eur else 'a change to the flat'}. "
                                    "Only Property Management contacts the owner.")
        return {"ok": True, "status": "waiting_owner", "note": "Tell the guest the repair needs one more approval and "
                "when they will hear back; never mention the owner's money or a date the technician gave."}
    if outcome == "still_broken":
        tickets.records.update(rec["id"], status="open", reopened=now.isoformat())
        await tickets.raise_priority(tid, "P2_high", "repair job closed but the problem is still there")
        await tickets.add_event(tid, actor=actor, event_type="repair_reopened",
                                message=f"Repair job reopened: the problem is still there ({note[:160]}).")
        await tickets.add_task(tid, team="property_management", due=sla.task_due("property_management", "P2_high", now),
                               actor=actor, task=f"Reopened repair job ({d['description'][:80]}): the problem is still there.")
        return {"ok": True, "status": "reopened"}
    tickets.records.update(rec["id"], status="done", checked=now.isoformat(), note=note[:200])
    await tickets.add_event(tid, actor=actor, event_type="repair_done",
                            message=f"Property Management checked the work and closed the repair job: {note[:160]}")
    return {"ok": True, "status": "job closed", "note": "Ask the guest whether it really works now; the case closes "
            "only when they confirm (if not, report still_broken)."}
