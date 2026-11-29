"""A parking space (HOW_WE_WORK.md template 4).

    1  `check`: the parking calendar; full (or no garage) -> say so and recommend the nearest other parking
    2  `hold`: the space is held on the reservation number and a payment link goes out (simulated)
    3  `paid`: the hold becomes a booking and only now the guest gets the garage access instructions; no payment:
       one reminder (REMIND_AFTER), then the hold is released (RELEASE_AFTER), see `tick`
Never a booking or access instructions before the payment (what often goes wrong).

The parking calendar is simulated from the data pack: a property's garage spaces are the spaces that belong to its
flats ("garage space" in the flat's profile); a space is free when its flat has no guest for the dates and nobody
holds it. Price and timers are settings (assumptions): ARBIO_PARKING_EUR_PER_NIGHT (15).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from typing import Any

from app import arbio_data
from app.process import sla

REMIND_AFTER = timedelta(hours=6)
RELEASE_AFTER = timedelta(hours=24)
ACTIVE = ("held", "booked")


def price_per_night() -> int:
    return int(os.getenv("ARBIO_PARKING_EUR_PER_NIGHT", "15"))


def _context(booking_code: str) -> tuple[dict, dict, list[dict]]:
    pack = arbio_data._pack()
    r = arbio_data._reservation(booking_code)
    unit = pack["units_by_id"][r["unitResourceId"]]
    prop_pms = ".".join(unit["pmsId"].split(".")[:2])
    spaces = [u for u in pack["units"] if u["pmsId"].startswith(prop_pms + ".")
              and "garage" in ((u.get("profile") or {}).get("headline", "") + (u.get("profile") or {}).get("description", "")).lower()]
    return r, unit, spaces


def _nearest_other(booking_code: str) -> str:
    texts = [t for src, t in arbio_data.flat_texts(booking_code) if src.endswith("parking") or "parking" in t.lower()]
    return (texts[0][:200] if texts else "No parking on record: search the nearest public garage (web_search with the "
            "area, 'Parkhaus').")


def check(tickets: Any, booking: dict[str, Any], now: datetime) -> dict[str, Any]:
    code = booking["booking_code"]
    if not code.startswith("rsv-"):
        return {"ok": False, "error": "No parking calendar for this booking."}
    r, unit, spaces = _context(code)
    taken = {h["data"]["space"] for h in tickets.records.find("parking_hold", status=ACTIVE) if h["booking_code"] != code}
    free = [s for s in spaces if s["resourceId"] not in taken and (s["resourceId"] == unit["resourceId"] or arbio_data.unit_free(
        s["resourceId"], max(r["arrivalDate"], now.date().isoformat()), r["departureDate"]))]
    mine = tickets.records.latest("parking_hold", code, status=ACTIVE)
    if mine:
        return {"ok": True, "already": mine["status"], "space": mine["data"]["space_name"]}
    if not free:
        return {"ok": True, "free": False, "nearest_other": _nearest_other(code),
                "note": "Tell the guest the garage is full (or there is none) and recommend this nearest other parking."}
    nights = max(1, (datetime.fromisoformat(r["departureDate"]).date() - max(now.date(), datetime.fromisoformat(r["arrivalDate"]).date())).days)
    return {"ok": True, "free": True, "space": free[0]["profile"]["name"] + " garage space", "nights": nights,
            "price_eur": nights * price_per_night(), "note": "Say the price; hold it with hold_parking after the guest's yes."}


async def hold(tickets: Any, booking: dict[str, Any], ticket_id: str, now: datetime, actor: str) -> dict[str, Any]:
    c = check(tickets, booking, now)
    if not c.get("ok") or not c.get("free"):
        return {**c, "ok": False, "error": c.get("error") or "No free space to hold."}
    _, unit, spaces = _context(booking["booking_code"])
    space = next(s for s in spaces if s["profile"]["name"] + " garage space" == c["space"])
    tickets.records.add("parking_hold", booking["booking_code"], ticket_id=ticket_id, status="held",
                        due_at=(now + RELEASE_AFTER).isoformat(),
                        data={"space": space["resourceId"], "space_name": c["space"], "price_eur": c["price_eur"],
                              "reservation": booking["booking_code"], "held_at": now.isoformat()})
    await tickets.add_event(ticket_id, actor=actor, event_type="parking_hold",
                            message=f"Parking held on {booking['booking_code']}: {c['space']}, EUR {c['price_eur']}. "
                                    "Payment link sent (simulated); access instructions only after the payment.")
    return {"ok": True, "held": c["space"], "price_eur": c["price_eur"], "note": (
        "Tell the guest the space is held for them and the payment link is on its way; the garage access instructions "
        f"come right after the payment. Without a payment the hold ends after {int(RELEASE_AFTER.total_seconds() // 3600)} h.")}


async def paid(tickets: Any, booking_code: str, now: datetime, actor: str = "Arbio payments") -> dict[str, Any]:
    h = tickets.records.latest("parking_hold", booking_code, status="held")
    if not h:
        return {"ok": False, "error": "No parking hold waiting for a payment."}
    tickets.records.update(h["id"], status="booked", paid_at=now.isoformat())
    await tickets.add_event(h["ticket_id"], actor=actor, event_type="parking_booked",
                            message=f"Payment received: {h['data']['space_name']} booked. Garage access instructions sent "
                                    "to the guest (simulated).")
    return {"ok": True, "booked": h["data"]["space_name"]}


async def tick(tickets: Any, booking_code: str, now: datetime, send_guest) -> list[str]:
    """No payment: one reminder, then the hold is released."""
    done = []
    for h in tickets.records.find("parking_hold", booking_code, status="held"):
        held_at = datetime.fromisoformat(h["data"]["held_at"])
        if now >= held_at + RELEASE_AFTER:
            tickets.records.update(h["id"], status="released")
            await tickets.add_event(h["ticket_id"], actor="Arbio process clock", event_type="parking_released",
                                    message="No payment: the parking hold was released.")
            await send_guest(booking_code, "The parking space we held for you was released because the payment did not "
                                           "arrive. Write to us if you still need one.")
            done.append("released")
        elif now >= held_at + REMIND_AFTER and not h["data"].get("reminded"):
            tickets.records.update(h["id"], reminded=now.isoformat())
            await send_guest(booking_code, f"Reminder: your parking space is held until "
                                           f"{sla.due_label(held_at + RELEASE_AFTER)}; it is booked as soon as the payment arrives.")
            done.append("reminded")
    return done
