"""The flat is not clean when the guest arrives (HOW_WE_WORK.md template 9).

    1  apologise; photos: guests cannot send photos on any of Mia's channels (voice, chat, the reservation page has no
       upload), so the cleaning partner takes the photos when it arrives (task text). A stated deviation, see
       docs/HOW_WE_WORK_MAPPING.md
    2  the cleaning partner is told (dispatch_housekeeping books the person) and gets the decision task
    3  the partner decides: quick_clean | move | neither (`decision`)
    4  quick clean: the guest gets the time the flat is ready, a place for the luggage and a café tip
    5  move possible: the closest flat is held (same building first) and offered; a no is a full refund
    6  neither: the booking is cancelled with a full refund and the case goes to Guest Experience
Never ask the guest to wait without saying until when: every branch returns a time or a refund.
"""

from __future__ import annotations

from typing import Any

from app import arbio_data
from app.process import moves, sla
from app.sim_clock import clock

DECISION_TASK = ("Flat not clean on arrival at {flat}: take photos when you arrive and decide: quick clean (give the time "
                 "it is ready), not cleanable but a move is possible, or neither.")


async def ask_partner(tickets: Any, booking: dict[str, Any], ticket_id: str, actor: str) -> None:
    await tickets.add_task(ticket_id, team="cleaning_partner", due=sla.task_due("cleaning_partner", "P1_urgent", clock.now()),
                           actor=actor, task=DECISION_TASK.format(flat=booking["flat_name"]))


async def decision(tickets: Any, booking: dict[str, Any], ticket_id: str, choice: str, ready_at: str, actor: str) -> dict[str, Any]:
    code = booking["booking_code"]
    await tickets.add_event(ticket_id, actor=actor, event_type="cleaning_decision",
                            message=f"Cleaning partner decided: {choice}" + (f", ready at {ready_at}" if ready_at else ""))
    if choice == "quick_clean":
        if not ready_at:
            return {"ok": False, "error": "A quick clean needs the time the flat is ready (ready_at): never ask the guest "
                                          "to wait without a time."}
        return {"ok": True, "ready_at": ready_at, "note": (
            f"Tell the guest the flat is ready at {ready_at}, that they can leave their luggage (in the flat or the "
            "storage the house manual names), and give a café tip nearby (web_search with the area).")}
    r = arbio_data._reservation(code) if code.startswith("rsv-") else None
    if choice == "move" and r:
        ci = max(r["arrivalDate"], clock.now().date().isoformat())
        first = next(iter(arbio_data.alternatives(code, ci, r["departureDate"]).get("options") or []), None)
        if first:
            held = await moves.hold(tickets, booking, ticket_id, {
                "flat": first["flat"], "check_in": ci, "check_out": r["departureDate"], "fixable_within_3h": False,
                "flat_usable": False, "reason": "flat not clean on arrival, cannot be cleaned quickly"}, actor)
            return {**held, "note": f"{held.get('note', '')} If the guest says no, decline_move cancels with a full refund."}
    refund = await moves.decline(tickets, booking, ticket_id, False, actor)
    await tickets.add_task(ticket_id, team="guest_experience", due=sla.task_due("guest_experience", "P2_high", clock.now()),
                           actor=actor, task=f"Flat not clean and no move possible at {booking['flat_name']}: booking "
                                             "cancelled with a full refund. Take over the case with the guest.")
    return {**refund, "note": "Tell the guest the booking is cancelled with a full refund, help with a place for "
            "tonight, and that Guest Experience follows up."}


def arrived_today(booking_code: str) -> bool:
    r = arbio_data._reservation(booking_code) if booking_code.startswith("rsv-") else None
    return bool(r and r["arrivalDate"] == clock.now().date().isoformat())
