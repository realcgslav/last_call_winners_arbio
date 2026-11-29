"""Danger and building emergencies (HOW_WE_WORK.md template 11), with the guide's clocks in code.

    danger            the guest calls 112; Guest Communication calls the Property Management lead on duty (a task due
                      at once and a logged call), Mia stays with the guest
    building or flat  `report` needs the danger answer and the scope; only this flat goes the normal repair way
    5 minutes         first message to the guest (what happens next)
    30 minutes        the guest is updated at least this often (the case worker's 45-minute message pause is lifted)
    15 minutes        no answer or no plan from the building management: call again
    60 minutes        no plan: the Property Management lead decides about spending money or a move (task, once)
    07:00             end of the night shift: the case is marked solved, contained or open and handed over; the local
                      team confirms in the morning that it owns the case
Nobody from Arbio or the cleaning partner touches heating, hot water, the lift or the building's wiring:
`touches_building_system` blocks a technician or cleaner job for those while a building emergency is open.

`due_actions` is pure (record + now -> what is due), so the clocks are tested without a running worker.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from app.process import sla

FIRST_MESSAGE = timedelta(minutes=5)
UPDATE_EVERY = timedelta(minutes=30)
CALL_AGAIN = timedelta(minutes=15)
LEAD_DECIDES = timedelta(minutes=60)
RETRY = timedelta(minutes=5)   # a woken action that is still due after this gets its fallback
SHIFT_END = 7   # 07:00, the night phone hands over
BUILDING_SYSTEMS = re.compile(r"heat|heiz|hot water|warm ?wasser|boiler|lift|elevator|aufzug|wiring|electric|strom|power|"
                              r"fuse|sicherung|water|wasser|house door|haustür", re.I)

UPDATE_TEXT = {
    "en": "Update on the building problem: we are in contact with the building management and will update you again by {t}.",
    "de": "Kurzes Update zum Problem im Haus: Wir sind mit der Hausverwaltung in Kontakt und melden uns spätestens um {t} wieder.",
    "pl": "Aktualizacja w sprawie problemu w budynku: jesteśmy w kontakcie z zarządcą i odezwiemy się najpóźniej o {t}.",
    "fr": "Point sur le problème de l'immeuble : nous sommes en contact avec le syndic et revenons vers vous avant {t}.",
    "es": "Novedades sobre el problema del edificio: estamos en contacto con la administración y le escribimos antes de las {t}.",
    "it": "Aggiornamento sul problema dell'edificio: siamo in contatto con l'amministrazione e la aggiorniamo entro le {t}.",
}


def _t(iso: str | None) -> datetime | None:
    return datetime.fromisoformat(iso) if iso else None


def due_actions(rec: dict[str, Any], now: datetime) -> list[str]:
    """What the guide's clocks require now for one open emergency record."""
    d = rec["data"]
    opened = _t(d["opened_sim"])
    last_update = _t(d.get("last_update_sim"))
    out = []
    if not last_update and now >= opened + FIRST_MESSAGE:
        out.append("first_message")
    elif last_update and now >= last_update + UPDATE_EVERY:
        out.append("update")
    if not d.get("plan"):
        last_call = _t(d.get("last_call_sim")) or opened
        if now >= last_call + CALL_AGAIN:
            out.append("call_again")
        if now >= opened + LEAD_DECIDES and not d.get("lead_task"):
            out.append("lead_decides")
    if d.get("night_shift") and not d.get("shift_status") and not sla.is_night(now):
        out.append("night_handover")
    return out


def touches_building_system(details: str) -> bool:
    return bool(BUILDING_SYSTEMS.search(details or ""))


class Emergencies:
    """Open emergencies per booking, on the process_records table (kind 'emergency')."""

    def __init__(self, tickets: Any) -> None:
        self.tickets = tickets

    @property
    def records(self):
        return self.tickets.records

    def open_for(self, booking_code: str) -> dict[str, Any] | None:
        return self.records.latest("emergency", booking_code, status="open")

    async def call_pm_lead(self, booking_code: str, ticket_id: str, reason: str, now: datetime,
                           actor: str = "Arbio AI Voice Agent") -> bool:
        """Danger: the Property Management lead on duty is called at once (task + logged call), once per case."""
        if any(r["ticket_id"] == ticket_id for r in self.records.find("danger_call", booking_code)):
            return False
        await self.tickets.raise_priority(ticket_id, "P0_critical", "acute danger")
        await self.tickets.add_task(ticket_id, team="property_management", due=sla.task_due("property_management", "P0_critical", now),
                                    task=f"Property Management lead on duty: guest in danger ({reason[:120]}). The guest was "
                                         "told to call 112; call the guest back now.", actor=actor)
        await self.tickets.add_event(ticket_id, actor=actor, event_type="contact",
                                     message="Phone to the Property Management lead on duty: guest in danger, 112 advised "
                                             "(call simulated).")
        self.records.add("danger_call", booking_code, ticket_id=ticket_id, status="done", data={"at": now.isoformat()})
        return True

    async def report(self, booking_code: str, ticket_id: str, *, scope: str, danger: bool, what: str, now: datetime,
                     actor: str = "Arbio AI Voice Agent") -> dict[str, Any]:
        """Steps 1-3: the danger answer first, then building or flat; a building case opens the emergency clocks."""
        if danger:
            await self.call_pm_lead(booking_code, ticket_id, what, now, actor)
        if scope != "building":
            return {"ok": True, "scope": "flat", "note": "Only this flat: the normal repair way (dispatch_maintenance) "
                    "after one safe remote step."}
        rec = self.open_for(booking_code)
        if not rec:
            rec = self.records.add("emergency", booking_code, ticket_id=ticket_id, status="open", data={
                "what": what[:300], "opened_sim": now.isoformat(), "night_shift": sla.is_night(now),
                "danger": danger, "calls": []})
            await self.tickets.raise_priority(ticket_id, "P1_urgent", "building emergency")
            await self.tickets.add_event(ticket_id, actor=actor, event_type="emergency_opened",
                                         message=f"Building emergency: {what[:200]}. First message to the guest by "
                                                 f"{sla.due_label(now + FIRST_MESSAGE)}, updates every 30 min.")
            await self.tickets.add_task(ticket_id, team="guest_communication", due=sla.due_label(now + CALL_AGAIN),
                                        task="Call the building management's emergency line and log every call "
                                             "(Arbio staff never touch heating, hot water, the lift or the wiring).",
                                        actor=actor)
        return {"ok": True, "scope": "building", "emergency": rec["id"],
                "first_message_by": sla.due_label(now + FIRST_MESSAGE),
                "note": ("Tell the guest now what happens next: you call the building management's emergency line and "
                         "update them at least every 30 minutes. Call them with contact (who: building management). "
                         "Nobody from Arbio touches heating, hot water, the lift or the wiring."
                         + (" At night a building's heating is usually not fixed before the morning: say so honestly."
                            if sla.is_night(now) else ""))}

    def log_call(self, booking_code: str, who: str, now: datetime) -> None:
        rec = self.open_for(booking_code)
        if rec and re.search(r"building|haus|verwalt|management|hausmeister|janitor", who or "", re.I):
            self.records.update(rec["id"], last_call_sim=now.isoformat(), calls=[*rec["data"].get("calls", []),
                                                                               {"who": who[:80], "at": now.isoformat()}])

    def guest_told(self, booking_code: str, now: datetime) -> None:
        rec = self.open_for(booking_code)
        if rec:
            self.records.update(rec["id"], last_update_sim=now.isoformat())

    async def update(self, booking_code: str, *, now: datetime, plan: str | None = None, status: str | None = None,
                     note: str = "", actor: str = "Arbio case worker") -> dict[str, Any]:
        """A plan from the building management, or the end-of-shift status (solved | contained | open)."""
        rec = self.open_for(booking_code)
        if not rec:
            return {"ok": False, "error": "No open building emergency for this guest."}
        fields: dict[str, Any] = {}
        if plan:
            fields["plan"] = plan[:300]
        if status in ("solved", "contained", "open"):
            fields["shift_status"] = status
        rec = self.records.update(rec["id"], status="closed" if status == "solved" else None, **fields)
        msg = " · ".join(x for x in (f"plan: {plan}" if plan else "", f"shift status: {status}" if status else "", note) if x)
        await self.tickets.add_event(rec["ticket_id"], actor=actor, event_type="emergency_update", message=msg[:400] or "update")
        if status in ("contained", "open"):
            await self.handover(rec, now, actor)
        return {"ok": True, "status": status or "open", "plan": rec["data"].get("plan")}

    async def handover(self, rec: dict[str, Any], now: datetime, actor: str) -> None:
        """Step 6: the morning team confirms it owns the case."""
        await self.tickets.add_task(rec["ticket_id"], team="property_management", actor=actor,
                                    due=sla.due_label(sla.next_start("property_management", now) + timedelta(hours=1)),
                                    task="Night handover: confirm that the local team owns this building emergency case.")

    async def tick(self, booking_code: str, now: datetime, wake_worker, send_guest) -> list[str]:
        """Run the clocks for this guest's open emergency. Messages and calls wake the case worker (it writes in the
        guest's language); if a due message still has not gone out RETRY later, a fixed update goes out instead.
        Tasks that need no model are created directly. Each action wakes at most once per RETRY."""
        rec = self.open_for(booking_code)
        if not rec:
            return []
        woke = dict(rec["data"].get("woke") or {})
        done = []
        for action in due_actions(rec, now):
            last = _t(woke.get(action))
            if last and now < last + RETRY:
                continue
            if last and action in ("first_message", "update"):
                await send_guest(booking_code, self.fixed_update(booking_code, now))
                self.guest_told(booking_code, now)
                action = f"{action}_fallback"
            else:
                await self._act(rec, action, now, wake_worker)
            woke[action.removesuffix("_fallback")] = now.isoformat()
            done.append(action)
        if done:
            self.records.update(rec["id"], woke=woke)
        return done

    def fixed_update(self, booking_code: str, now: datetime) -> str:
        from app import arbio_data
        from app.ticket_service import guest_lang
        lang = guest_lang((arbio_data.stay_info(booking_code) or {}).get("language") if booking_code.startswith("rsv-") else "en")
        return UPDATE_TEXT.get(lang, UPDATE_TEXT["en"]).format(t=(now + UPDATE_EVERY).strftime("%H:%M"))

    async def _act(self, rec: dict[str, Any], action: str, now: datetime, wake_worker) -> None:
        tid, code = rec["ticket_id"], rec["booking_code"]
        if action in ("first_message", "update"):
            nxt = (now + UPDATE_EVERY).strftime("%H:%M")
            await wake_worker(code, {"kind": "emergency_update", "text": f"Building emergency: the guest must hear from "
                                     f"us now ({action.replace('_', ' ')}): what happens next; next update by {nxt}."})
        elif action == "call_again":
            self.records.update(rec["id"], last_call_sim=now.isoformat())   # the next repeat is due 15 min from now
            await wake_worker(code, {"kind": "emergency_call_again", "text": "No answer or plan from the building "
                                     "management for 15 minutes: call their emergency line again (contact) and log it."})
        elif action == "lead_decides":
            self.records.update(rec["id"], lead_task=now.isoformat())
            await self.tickets.add_task(tid, team="property_management", due=sla.task_due("property_management", "P1_urgent", now),
                                        task="Property Management lead: no plan from the building management after 60 "
                                             "minutes. Decide about spending money (hotel, heaters) or a move.",
                                        actor="Arbio process clock")
        elif action == "night_handover":
            self.records.update(rec["id"], shift_status="open")
            await self.tickets.add_event(tid, actor="Arbio process clock", event_type="emergency_update",
                                         message="End of the night shift: marked open and handed over.")
            await self.handover(rec, now, "Arbio process clock")
