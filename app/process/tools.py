"""The process tools of HOW_WE_WORK.md, shared by the live call (app/call/tools.py) and the case worker.

One declaration and one implementation per tool, so both channels follow the same flow. The callers keep their own
gates: identity, the playbook allow-list, the guest's clear yes for anything binding (`NEEDS_YES`). The reconciler
of promises (promises.py) runs through the same callers and gets no extra powers.
"""

from __future__ import annotations

from typing import Any

from app.process import access, cleaning, moves, parking, repairs, stays
from app.sim_clock import clock

S = {"type": "string"}
B = {"type": "boolean"}


def _decl(name: str, description: str, props: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"name": name, "description": description,
            "parameters": {"type": "object", "properties": props, "required": required}}


DECLARATIONS: dict[str, dict[str, Any]] = {d["name"]: d for d in (
    _decl("report_building_emergency",
          "Template 11. Ask FIRST whether anyone is in danger, then decide: the building (neighbours affected, water from "
          "the ceiling, lift, house door, no heating or water for the house) or only this flat. Building: opens the "
          "emergency case with Arbio's clocks (first message 5 min, updates every 30 min). Only this flat: normal repair.",
          {"anyone_in_danger": B, "scope": {"type": "string", "enum": ["building", "flat"]}, "what": S},
          ["anyone_in_danger", "scope", "what"]),
    _decl("update_emergency",
          "Building emergency: record the plan the building management gave, or at the end of the night shift the status "
          "solved | contained | open (contained/open are handed to the local team).",
          {"plan": S, "status": {"type": "string", "enum": ["solved", "contained", "open"]}, "note": S}, []),
    _decl("hold_flat",
          "Template 10, step 4: hold a replacement flat (from find_alternative_flats) BEFORE you mention a move to the guest. "
          "Say why the move is needed: it is refused when the problem can be fixed within 1 to 3 hours and the flat is usable.",
          {"flat": S, "check_in": S, "check_out": S, "fixable_within_3h": B, "flat_usable": B, "reason": S},
          ["flat", "check_in", "check_out", "fixable_within_3h", "flat_usable", "reason"]),
    _decl("offer_move",
          "Template 10, step 5: record the ONE option you now offer the guest (the held flat), with any downgrade said "
          "clearly. Then ask if they are happy to move.",
          {"downgrade_said": S}, []),
    _decl("confirm_move",
          "The guest said yes to the offered move: the booking is moved, new check-in details are sent by hand, Central "
          "Ops fixes the cleanings of both flats, the empty flat is blocked and Property Management is told.", {}, []),
    _decl("decline_move",
          "The guest said no to the offered move (or no flat is free): the booking is cancelled with a full refund (a "
          "lockout, an unclean flat or a double booking), or the unused nights are cancelled for free.",
          {"unused_nights_only": B}, []),
    _decl("check_parking", "Template 4: is a parking space free for the guest's stay? If full, the nearest other garage.",
          {}, []),
    _decl("hold_parking", "Template 4: hold the free space on the reservation number and send a payment link. Access "
          "instructions follow only after the payment.", {}, []),
    _decl("answer_stay_change", "The cleaning partner answered a requested late check-out / early check-in / extension "
          "(yes or no). Yes moves the cleaning in the plan; the guest gets the answer the same day.",
          {"approved": B, "note": S}, ["approved"]),
    _decl("partner_cleaning_decision", "Template 9: the cleaning partner decided about a flat that was not clean: "
          "quick_clean (with the time it is ready), move, or neither.",
          {"decision": {"type": "string", "enum": ["quick_clean", "move", "neither"]}, "ready_at": S}, ["decision"]),
    _decl("repair_report", "Template 7: what the technician / Property Management reported. fixed: PM checked and closes "
          "the job, then ask the guest whether it really works; still_broken reopens it; over_budget or change_to_flat: the "
          "owner's written consent via Property Management first.",
          {"outcome": {"type": "string", "enum": ["fixed", "still_broken", "over_budget", "change_to_flat"]},
           "cost_eur": {"type": "integer"}, "note": S}, ["outcome"]),
    _decl("key_returned", "Template 6, step 3: the cleaning partner found the backup key back in place: closes the key job.",
          {"note": S}, []),
)}

LIVE_TOOLS = ("report_building_emergency", "hold_flat", "offer_move", "confirm_move", "decline_move", "check_parking",
              "hold_parking")
WORKER_TOOLS = tuple(DECLARATIONS)
NEEDS_YES = {"confirm_move": "move", "decline_move": "move", "hold_parking": "parking"}   # binding: the guest's clear yes
READ_ONLY = {"check_parking"}


async def run(tickets: Any, booking: dict[str, Any], ticket_id: str, name: str, a: dict[str, Any],
              actor: str = "Arbio AI Voice Agent") -> dict[str, Any]:
    code, now = booking["booking_code"], clock.now()
    if name == "report_building_emergency":
        return await tickets.emergencies.report(code, ticket_id, scope=a.get("scope", "flat"), danger=bool(a.get("anyone_in_danger")),
                                                what=str(a.get("what", ""))[:300], now=now, actor=actor)
    if name == "update_emergency":
        return await tickets.emergencies.update(code, now=now, plan=a.get("plan"), status=a.get("status"),
                                                note=str(a.get("note", ""))[:300], actor=actor)
    if name == "hold_flat":
        return await moves.hold(tickets, booking, ticket_id, a, actor)
    if name == "offer_move":
        return await moves.offer(tickets, booking, ticket_id, str(a.get("downgrade_said") or ""), actor)
    if name == "confirm_move":
        return await moves.confirm(tickets, booking, ticket_id, actor)
    if name == "decline_move":
        return await moves.decline(tickets, booking, ticket_id, bool(a.get("unused_nights_only")), actor)
    if name == "check_parking":
        return parking.check(tickets, booking, now)
    if name == "hold_parking":
        return await parking.hold(tickets, booking, ticket_id, now, actor)
    if name == "answer_stay_change":
        return await stays.answer(tickets, booking, bool(a.get("approved")), str(a.get("note") or ""), now, actor)
    if name == "partner_cleaning_decision":
        return await cleaning.decision(tickets, booking, ticket_id, a.get("decision", ""), str(a.get("ready_at") or ""), actor)
    if name == "repair_report":
        return await repairs.report(tickets, booking, str(a.get("outcome") or "fixed"), int(a.get("cost_eur") or 0),
                                    str(a.get("note") or ""), now, actor)
    if name == "key_returned":
        return await access.key_returned(tickets, booking, str(a.get("note") or ""), actor)
    return {"ok": False, "error": f"Unknown process tool {name}"}

