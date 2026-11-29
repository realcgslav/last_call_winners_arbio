"""A guest cannot get in (HOW_WE_WORK.md template 6).

    1  remote open / a fresh code (app/ticket_service.execute_flat_action); stay until the guest says they are in
    2  `use_backup_key`: where the backup key is (its code only by SMS, never said)
    3  from that moment a key job stays open until the key is back: the cleaning partner checks it at the next
       cleaning (`key_returned` closes it; closing the lockout case does not)
    4  no way in (lock offline, no backup): Property Management on call / a locksmith, and a move MUST be offered:
       `no_way_in` holds the best replacement right away, so Mia can offer it; a no to the move is a full refund
A child locked inside or a medical need is danger: 112 first (Decision 1's danger question, app/decision_engine.py).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from app import arbio_data
from app.process import moves, sla
from app.sim_clock import clock

BACKUP_RE = re.compile(r"backup|spare key|ersatzschl|reserveschl|key ?box|schlüsselbox|keysafe", re.I)


def backup_key(booking_code: str) -> str | None:
    """Where the backup key is, from the flat's and building's notes (codes are cut out: they go by SMS only)."""
    for _src, text in arbio_data.flat_texts(booking_code) if booking_code.startswith("rsv-") else []:
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
            if BACKUP_RE.search(sentence) and "door code" not in sentence.lower():
                return re.sub(r"\bcode\s*\d{3,}\b[^.]*", "code by SMS", sentence).strip(" *")[:200]
    return None


def next_cleaning(booking_code: str) -> str:
    """The flat's next planned cleaning (the cleaning partner checks the key then), else the guest's departure."""
    r = arbio_data._reservation(booking_code)
    if not r:
        return clock.now().date().isoformat()
    today = clock.now().date().isoformat()
    days = sorted(j["scheduledDate"] for j in arbio_data._pack()["cleaning_and_repairs"]
                  if j["unitResourceId"] == r["unitResourceId"] and j["department"] == "housekeeping"
                  and j["status"] == "not_started" and j["scheduledDate"] >= today)
    return days[0] if days else r["departureDate"]


async def use_backup_key(tickets: Any, booking: dict[str, Any], ticket_id: str, actor: str) -> dict[str, Any]:
    code = booking["booking_code"]
    where = backup_key(code)
    if not where:
        return await no_way_in(tickets, booking, ticket_id, "no backup key on record", actor)
    if not tickets.records.latest("key_out", code, status="open"):
        check = next_cleaning(code)
        tickets.records.add("key_out", code, ticket_id=ticket_id, status="open", due_at=check,
                            data={"where": where, "since": clock.now().isoformat()})
        await tickets.add_task(ticket_id, team="cleaning_partner", due=f"{date.fromisoformat(check).strftime('%a %d.%m.')} 12:00",
                               actor=actor, task=f"Backup key used at {booking['flat_name']}: check at the next cleaning "
                                                 f"that the backup key is back ({where}). The key job stays open until then.")
    await tickets.add_event(ticket_id, actor=actor, event_type="access_sent",
                            message=f"Backup key location given ({where}); its code sent by SMS (simulated).")
    return {"ok": True, "backup_key": where, "note": "Tell the guest where the backup key is (the code is on its way by "
            "SMS, never say it) and stay with them until they say they are inside."}


async def key_returned(tickets: Any, booking: dict[str, Any], note: str, actor: str) -> dict[str, Any]:
    rec = tickets.records.latest("key_out", booking["booking_code"], status="open")
    if not rec:
        return {"ok": False, "error": "No open backup key job for this flat."}
    tickets.records.update(rec["id"], status="closed", returned=clock.now().isoformat(), note=note[:200])
    t = tickets.get_ticket(rec["ticket_id"]) or {}
    for e in t.get("events", []):
        if e["event_type"] == "task" and "backup key" in (e["metadata"].get("task") or "").lower() and not e["metadata"].get("done"):
            await tickets.set_task_done(rec["ticket_id"], e["id"], "backup key is back", actor=actor)
    return {"ok": True, "closed": "backup key job"}


async def no_way_in(tickets: Any, booking: dict[str, Any], ticket_id: str, why: str, actor: str) -> dict[str, Any]:
    """Step 4: Property Management on call or a locksmith, and the move that must be offered is held right away."""
    await tickets.raise_priority(ticket_id, "P1_urgent", f"no way in: {why}")
    await tickets.add_task(ticket_id, team="property_management", due=sla.task_due("property_management", "P1_urgent", clock.now()),
                           actor=actor, task=f"Guest cannot get into {booking['flat_name']} ({why}): on-call colleague or a "
                                             "locksmith to open on site; call the guest when on the way.")
    out: dict[str, Any] = {"ok": False, "needs_field_ops": True, "no_backup": why == "no backup key on record",
                           "error": f"No way in yet ({why}). Property Management on call / a locksmith is on it."}
    r = arbio_data._reservation(booking["booking_code"]) if booking["booking_code"].startswith("rsv-") else None
    if r:
        ci = max(r["arrivalDate"], clock.now().date().isoformat())
        alts = arbio_data.alternatives(booking["booking_code"], ci, r["departureDate"])
        first = next(iter(alts.get("options") or []), None)
        if first:
            held = await moves.hold(tickets, booking, ticket_id, {
                "flat": first["flat"], "check_in": ci, "check_out": r["departureDate"], "fixable_within_3h": False,
                "flat_usable": False, "reason": f"lockout: {why}"}, actor)
            if held.get("ok"):
                out.update(move_held=held["held"], downgrade=held["downgrade"])
    out["note"] = ("A move MUST be offered (Arbio process 6): " + (
        f"{out['move_held']} is held: offer it with offer_move, together with the time of the on-site visit. If the "
        "guest says no to the move, decline_move gives a full refund." if out.get("move_held") else
        "no flat is free; tell the guest the time of the on-site visit and that the unused nights are free to cancel."))
    return out


async def key_tick(tickets: Any, booking_code: str, now: Any) -> list[str]:
    """The key job stays open until the key is back: after the check day, Property Management is asked once."""
    done = []
    for rec in tickets.records.find("key_out", booking_code, status="open"):
        if rec["due_at"] and now.date().isoformat() > rec["due_at"] and not rec["data"].get("escalated"):
            tickets.records.update(rec["id"], escalated=now.isoformat())
            await tickets.add_task(rec["ticket_id"], team="property_management", actor="Arbio process clock",
                                   due=sla.task_due("property_management", "P2_high", now),
                                   task=f"Backup key still not back ({rec['data']['where']}): get it back or replace it.")
            done.append("escalated")
    return done
