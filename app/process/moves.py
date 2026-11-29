"""Moving a guest to another flat (HOW_WE_WORK.md template 10; also the way out of templates 6, 9 and 11).

Order enforced in code: a move only when needed (not fixable within 1-3 h in a usable flat) -> hold the replacement
(`hold`) -> offer that ONE option with any downgrade (`offer`) -> the guest's yes (`confirm`) or no (`decline`).
Nothing can be offered without a hold, nothing confirmed without an offer. The case is not closed here: it closes
only when the guest confirms (close_cases), and no answer is not a yes.

Not settled at Arbio (our defaults, as settings):
- how long the empty flat stays blocked: ARBIO_EMPTY_FLAT_BLOCK = "stay" (until the original departure) or a number
  of nights;
- whether Guest Communication may start a move before Guest Experience agrees: yes by default, Guest Experience gets
  a task to review it (ARBIO_MOVE_NEEDS_GX=1 makes confirm wait for Guest Experience instead).
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from typing import Any

from app import arbio_data
from app.process import sla
from app.sim_clock import clock

ACTIVE = ("held", "offered")


def _sla_due(team: str, priority: str = "P1_urgent") -> str:
    return sla.task_due(team, priority, clock.now())


def held(tickets: Any, booking_code: str) -> dict[str, Any] | None:
    return tickets.records.latest("flat_hold", booking_code, status=ACTIVE)


def _held_by_others(tickets: Any, booking_code: str, unit_id: str, check_in: str, check_out: str) -> bool:
    return any(r["booking_code"] != booking_code and r["data"]["unit_id"] == unit_id
               and r["data"]["check_in"] < check_out and r["data"]["check_out"] > check_in
               for r in tickets.records.find("flat_hold", status=ACTIVE))


async def hold(tickets: Any, booking: dict[str, Any], ticket_id: str, a: dict[str, Any], actor: str) -> dict[str, Any]:
    """Steps 2-4: is the move needed, is the flat one of the guide's options, then hold it."""
    code = booking["booking_code"]
    if a.get("fixable_within_3h") and a.get("flat_usable"):
        return {"ok": False, "move_not_needed": True, "error": (
            "No move: the problem can be fixed within 1 to 3 hours and the flat is usable, so the guest stays (Arbio "
            "process 10, step 2). Give the fix a time instead.")}
    ci, co = str(a.get("check_in", ""))[:10], str(a.get("check_out", ""))[:10]
    alts = arbio_data.alternatives(code, ci, co)
    if not alts.get("ok"):
        return alts
    want = str(a.get("flat", "")).strip().lower()
    opts = [o for o in alts["options"] if not _held_by_others(tickets, code, o["unit_id"], ci, co)]
    pick = next((o for o in opts if o["flat"].lower() == want), None)
    if not pick:
        return {"ok": False, "error": "That flat is not a free option for this stay. Use find_alternative_flats and hold "
                                      "the first fitting option.", "options": [o["flat"] for o in opts]}
    if opts and pick["rank"] > opts[0]["rank"]:
        return {"ok": False, "error": f"Arbio's order says {opts[0]['flat']} ({opts[0]['where']}) comes first: hold that one."}
    old = held(tickets, code)
    if old:
        tickets.records.update(old["id"], status="released", why="replaced by a new hold")
    rec = tickets.records.add("flat_hold", code, ticket_id=ticket_id, status="held", data={
        "unit_id": pick["unit_id"], "flat": pick["flat"], "where": pick["where"], "check_in": ci, "check_out": co,
        "downgrade": pick["downgrade"], "reason": str(a.get("reason", ""))[:200], "from_flat": booking["flat_name"]})
    await tickets.add_event(ticket_id, actor=actor, event_type="move_hold",
                            message=f"Held {pick['flat']} ({pick['where']}) {ci} to {co} for a move: {rec['data']['reason']}")
    await tickets.add_task(ticket_id, team="central_ops", due=_sla_due("central_ops"), actor=actor,
                           task=f"Keep {pick['flat']} blocked {ci} to {co}: held for a move of {booking['flat_name']}.")
    return {"ok": True, "held": pick["flat"], "where": pick["where"], "downgrade": pick["downgrade"],
            "note": "Held. Now offer the guest this ONE option with offer_move: an honest apology"
                    + (f", say the downgrade clearly ({pick['downgrade']})" if pick["downgrade"] else "")
                    + ", and ask if they are happy to move."}


async def offer(tickets: Any, booking: dict[str, Any], ticket_id: str, downgrade_said: str, actor: str) -> dict[str, Any]:
    h = held(tickets, booking["booking_code"])
    if not h:
        return {"ok": False, "error": "Hold the replacement first (hold_flat): nothing is offered before it is held."}
    if h["data"]["downgrade"] and not downgrade_said.strip():
        return {"ok": False, "error": f"Say the downgrade clearly in the offer ({h['data']['downgrade']}) and pass it in downgrade_said."}
    tickets.records.update(h["id"], status="offered", offered_at=clock.now().isoformat())
    await tickets.add_event(ticket_id, actor=actor, event_type="move_offer",
                            message=f"Offered one option: {h['data']['flat']} ({h['data']['where']})"
                                    + (f", downgrade said: {downgrade_said}" if downgrade_said else ""))
    if os.getenv("ARBIO_MOVE_NEEDS_GX", "0") != "1":
        await tickets.add_task(ticket_id, team="guest_experience", due=_sla_due("guest_experience", "P2_high"), actor=actor,
                               task=f"Review the move to {h['data']['flat']} started by Guest Communication (Arbio default: "
                                    "a move may start before Guest Experience agrees).")
    return {"ok": True, "offered": h["data"]["flat"], "note": "Ask if they are happy to move. Only a clear yes is a yes."}


def _block_until(h: dict[str, Any]) -> str:
    setting = os.getenv("ARBIO_EMPTY_FLAT_BLOCK", "stay")
    if setting.isdigit():
        return (date.fromisoformat(h["data"]["check_in"]) + timedelta(days=int(setting))).isoformat()
    return h["data"]["check_out"]


async def confirm(tickets: Any, booking: dict[str, Any], ticket_id: str, actor: str) -> dict[str, Any]:
    """Step 6, yes: the booking moves and every team gets its part."""
    h = held(tickets, booking["booking_code"])
    if not h or h["status"] != "offered":
        return {"ok": False, "error": "There is no offered move: hold_flat, then offer_move, then the guest's yes."}
    if os.getenv("ARBIO_MOVE_NEEDS_GX", "0") == "1":
        await tickets.add_task(ticket_id, team="guest_experience", due=_sla_due("guest_experience", "P1_urgent"), actor=actor,
                               task=f"Approve the move to {h['data']['flat']}: the guest said yes.")
        tickets.records.update(h["id"], guest_yes=True)
        return {"ok": True, "pending": "guest_experience", "note": "Tell the guest Guest Experience confirms the move, with the time."}
    d = h["data"]
    tickets.records.update(h["id"], status="moved", moved_at=clock.now().isoformat())
    await tickets.add_event(ticket_id, actor=actor, event_type="move_confirmed",
                            message=f"Guest agreed: booking moved from {d['from_flat']} to {d['flat']} ({d['check_in']} to "
                                    f"{d['check_out']}). New check-in details sent by hand (simulated).")
    for team, task in (
            ("central_ops", f"Move the booking to {d['flat']} and fix the cleanings of BOTH flats ({d['from_flat']} and "
                            f"{d['flat']}); block {d['from_flat']} until {_block_until(h)}."),
            ("property_management", f"{d['from_flat']} is empty and blocked until {_block_until(h)} after a move: {d['reason']}"),
            ("guest_communication", f"Send the new check-in details for {d['flat']} by hand (a booking moved by hand stops "
                                    "the automatic messages).")):
        await tickets.add_task(ticket_id, team=team, task=task, due=_sla_due(team), actor=actor)
    return {"ok": True, "moved_to": d["flat"], "note": "Tell the guest the move is done, that the new check-in details "
            "are on their way, and ask them to confirm once they are in the new flat (the case closes then)."}


async def decline(tickets: Any, booking: dict[str, Any], ticket_id: str, unused_only: bool, actor: str) -> dict[str, Any]:
    """Step 6, no (or no flat free): cancel and refund in full, or cancel the unused nights for free."""
    code = booking["booking_code"]
    h = held(tickets, code)
    if h:
        tickets.records.update(h["id"], status="released", why="guest said no")
    r = arbio_data._reservation(code) if code.startswith("rsv-") else None
    total = int(((r or {}).get("pricing") or {}).get("accommodation") or booking.get("total_eur") or 0)
    what = ("Cancel the unused nights free of charge" if unused_only else f"Cancel the booking and refund it in full (EUR {total})")
    for team in ("central_ops", "finops"):
        await tickets.add_task(ticket_id, team=team, task=f"{what}: the guest said no to the move.", due=_sla_due(team, "P2_high"),
                               actor=actor)
    await tickets.add_event(ticket_id, actor=actor, event_type="refund_requested",
                            message=f"{what} (refund simulated; a refund alone does not close the case).",
                            metadata={"full_refund_eur": 0 if unused_only else total})
    return {"ok": True, "refund": "unused nights" if unused_only else f"full, EUR {total}",
            "note": "Tell the guest the cancellation and refund, when the money arrives (3-5 working days), and ask if "
                    "they need help with a place for tonight."}


def double_bookings(today: str, days: int = 7) -> list[dict[str, Any]]:
    """Step 1: today and the rest of the week, flats with two overlapping stays where BOTH guests have paid."""
    rs = [x for x in arbio_data._pack()["reservations"] if x["lifecycleState"] in arbio_data.ACTIVE_STATES
          and x.get("paymentState") == "paid"]
    end = (date.fromisoformat(today) + timedelta(days=days)).isoformat()
    out = []
    for i, a in enumerate(rs):
        for b in rs[i + 1:]:
            if a["unitResourceId"] == b["unitResourceId"] and a["arrivalDate"] < b["departureDate"] \
                    and b["arrivalDate"] < a["departureDate"] and max(a["arrivalDate"], b["arrivalDate"]) <= end \
                    and min(a["departureDate"], b["departureDate"]) >= today:
                out.append({"unit": a["unitResourceId"], "bookings": [a["resourceId"], b["resourceId"]]})
    return out
