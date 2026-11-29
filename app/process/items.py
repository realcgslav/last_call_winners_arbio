"""A baby cot or another item (HOW_WE_WORK.md template 5).

There is no self service: the guest asks Mia. `request` checks whether the flat or the building has the item (the
flat's equipment, the building's storage room and the knowledge notes, app/arbio_data.flat_texts) and gives the
cleaning partner a free job to bring or set it up. If the item is not on record, the cleaning partner is asked
directly (the guide: there is no reliable list of what each flat has). Something essential that should have been in
the flat and is missing: Guest Experience confirms it and decides about compensation on weekdays, Guest
Communication on weekends (app/process/sla.weekend_decider).
"""

from __future__ import annotations

import re
from typing import Any

from app import arbio_data
from app.process import sla
from app.sim_clock import clock

ESSENTIAL = re.compile(r"towel|linen|sheet|duvet|pillow|blanket|toilet paper|key|kettle|pan|pot|plate|cutlery|"
                       r"bettw|handt|kissen|decke", re.I)
STORAGE = re.compile(r"storage|abstell|keller|cupboard|schrank|under the bed|hallway", re.I)


def where(booking_code: str, item: str) -> str | None:
    """The first place on record that mentions the item (e.g. 'Travel cot: storage under the bed')."""
    words = [w for w in re.findall(r"[a-zäöüß]{3,}", (item or "").lower()) if w not in ("baby", "the", "and", "for")]
    if not words or not booking_code.startswith("rsv-"):
        return None
    for src, text in arbio_data.flat_texts(booking_code):
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
            if any(w in sentence.lower() for w in words) and (src.startswith("equipment") or STORAGE.search(sentence)):
                return f"{src.split(': ', 1)[-1]}: {sentence.strip(' *#')[:160]}"
    return None


async def request(tickets: Any, booking: dict[str, Any], ticket_id: str, item: str, actor: str) -> dict[str, Any]:
    item = (item or "").strip()[:80]
    if not item:
        return {"ok": False, "error": "Say which item the guest needs (item)."}
    now = clock.now()
    place = where(booking["booking_code"], item)
    due = sla.task_due("cleaning_partner", "P3_normal", now)
    task = (f"Bring / set up {item} at {booking['flat_name']} (on record: {place})." if place else
            f"Guest needs {item} at {booking['flat_name']}: it is not on record for this flat or building. Check the "
            "storage room and bring it, or say it is not available.")
    await tickets.add_task(ticket_id, team="cleaning_partner", due=due, actor=actor, task=task)
    note = (f"On record: {place}. The cleaning partner brings it (free), at the latest {due}." if place else
            f"Not on record: the cleaning partner checks the storage room and answers by {due}.")
    if ESSENTIAL.search(item):
        decider = sla.weekend_decider(now)
        await tickets.add_task(ticket_id, team=decider, due=sla.task_due(decider, "P2_high", now), actor=actor,
                               task=f"Essential item missing in the flat ({item}): confirm it and decide about compensation.")
        note += f" It is essential and should have been there: {decider.replace('_', ' ')} decides about compensation."
    return {"ok": True, "item": item, "on_record": place, "partner_by": due, "note": note}
