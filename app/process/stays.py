"""Late check-out, early check-in and extensions (HOW_WE_WORK.md templates 1-3), and the cleaning plan they move.

    request   after check_stay_change says it fits the calendar: nothing is promised yet. The cleaning partner (and
              for an extension Central Ops) get a task to answer today; the guest hears "requested, answer today"
    answer    the partner's yes or no. Yes: the cleaning really moves in the plan (`cleaning_change` records, read by
              the staff schedule and the calendar), an afternoon late check-out blocks the day, an extension removes
              the original departure cleaning; the payment link goes out only now. No: the guest is told the same day
    tick      no answer by the end of the partner's day: the guest still gets an answer today (a no, for now)
    ready     template 2, step 1: when the cleaner closes the departure cleaning and no repair is planned, the
              arriving guest gets the automatic message: before noon "ready from 12:00", after noon "come now"
The early check-in price is not settled at Arbio (free or paid): it is a setting, ARBIO_EARLY_CHECKIN_EUR (30), and
Mia says it as the current price. Payments and platform actions are simulated (case events and team tasks).
"""

from __future__ import annotations

import os
import re
from datetime import datetime
from typing import Any

from app import arbio_data
from app.process import sla

LABEL = {"extend": "Extension", "late_checkout": "Late check-out", "early_checkin": "Early check-in"}
FINISHED_RE = re.compile(r"finish|fertig|done|abgeschlossen|completed|closed", re.I)


def early_checkin_price() -> int:
    return int(os.getenv("ARBIO_EARLY_CHECKIN_EUR", "30"))


def _what(chk: dict[str, Any]) -> str:
    kind = chk["kind"]
    value = chk.get("new_departure") if kind == "extend" else chk.get("requested")
    return f"{LABEL[kind]} {'until' if kind != 'early_checkin' else 'from'} {value}"


async def request(tickets: Any, booking: dict[str, Any], ticket_id: str, chk: dict[str, Any], now: datetime,
                  actor: str) -> dict[str, Any]:
    code = booking["booking_code"]
    answer_by = sla.end_of_working_day("cleaning_partner", now)
    rec = tickets.records.add("stay_change", code, ticket_id=ticket_id, status="requested", due_at=answer_by.isoformat(),
                              data={"chk": chk, "requested_at": now.isoformat()})
    clean = chk.get("cleaning_that_day") or {}
    cleaning = (chk.get("cleaning_to_move") or f"{clean.get('job', 'the cleaning')} at {clean.get('time') or '?'}")
    await tickets.add_task(ticket_id, team="cleaning_partner", due=sla.due_label(answer_by), actor=actor,
                           task=f"{_what(chk)} at {booking['flat_name']} requested: can the cleaning move ({cleaning})? "
                                "Answer today, also if it is no.")
    if chk["kind"] == "extend":
        how = (f"Accept the extension request on {chk['channel']}; if that does not work, make a new booking by hand "
               "and remove the departure cleaning of the original booking." if chk.get("channel") != "direct" else
               "Extend the direct booking.")
        await tickets.add_task(ticket_id, team="central_ops", due=sla.task_due("central_ops", "P3_normal", now), actor=actor,
                               task=f"{how} Until {chk.get('new_departure')} (EUR {chk.get('price_eur')}).")
    await tickets.add_event(ticket_id, actor=actor, event_type="stay_change",
                            message=f"Requested (not yet confirmed): {_what(chk)}, EUR {chk.get('price_eur')}.",
                            metadata={**chk, "state": "requested"})
    return {"ok": True, "requested": _what(chk), "answer_by": sla.due_label(answer_by), "record": rec["id"],
            "note": (f"Tell the guest it is requested, not yet confirmed: the cleaning partner answers today, by "
                     f"{answer_by.strftime('%H:%M')}, and they hear back either way. No payment until it is confirmed.")}


def _cleaning_job(chk: dict[str, Any], booking_code: str) -> dict[str, Any] | None:
    r = arbio_data._reservation(booking_code)
    day = r["departureDate"] if chk["kind"] in ("late_checkout", "extend") else r["arrivalDate"]
    return next((j for j in arbio_data._pack()["cleaning_and_repairs"] if j["unitResourceId"] == r["unitResourceId"]
                 and j["department"] == "housekeeping" and j["status"] == "not_started" and j["scheduledDate"] == day), None)


def _move_cleaning(tickets: Any, booking_code: str, chk: dict[str, Any]) -> str:
    """The cleaning moves with the stay change in the plan the staff schedule uses (never only a note)."""
    job = _cleaning_job(chk, booking_code)
    if not job:
        return "no planned cleaning to move"
    if chk["kind"] == "extend":
        new_date = str(chk.get("new_departure", ""))[:10]
        change = {"job_id": job["jobId"], "date": new_date, "time": job.get("scheduledTime"), "removed_original": True}
        text = f"departure cleaning {job['scheduledDate']} removed, new departure cleaning {new_date}"
    elif chk["kind"] == "late_checkout":
        change = {"job_id": job["jobId"], "date": job["scheduledDate"], "time": chk.get("requested")}
        text = f"cleaning {job['scheduledDate']} moved to {chk.get('requested')}"
    else:
        return "the arrival cleaning stays (it must be done before the early check-in)"
    tickets.records.add("cleaning_change", booking_code, status="active", data=change)
    return text


def cleaning_overrides(tickets: Any) -> dict[int, dict[str, Any]]:
    """jobId -> its new date and time: read by the staff schedule (app/scheduler.py) and the calendar view."""
    return {r["data"]["job_id"]: r["data"] for r in tickets.records.find("cleaning_change", status="active")}


async def answer(tickets: Any, booking: dict[str, Any], approved: bool, note: str, now: datetime, actor: str) -> dict[str, Any]:
    code = booking["booking_code"]
    rec = tickets.records.latest("stay_change", code, status="requested")
    if not rec:
        return {"ok": False, "error": "No requested stay change waiting for an answer."}
    chk, tid = rec["data"]["chk"], rec["ticket_id"]
    if not approved:
        tickets.records.update(rec["id"], status="declined", answered=now.isoformat(), note=note[:200])
        await tickets.add_event(tid, actor=actor, event_type="stay_change", message=f"Not possible: {_what(chk)} ({note[:120]}).",
                                metadata={**chk, "state": "declined"})
        return {"ok": True, "approved": False, "note": "Tell the guest today that it is not possible, kindly, with the "
                "reason and the alternative (luggage storage, the standard time)."}
    moved = _move_cleaning(tickets, code, chk)
    tickets.records.update(rec["id"], status="confirmed", answered=now.isoformat(), cleaning=moved)
    if chk["kind"] == "late_checkout" and not chk.get("next_guest_arrives") and str(chk.get("requested", "")) >= "12:00":
        await tickets.add_task(tid, team="central_ops", due=sla.task_due("central_ops", "P2_high", now), actor=actor,
                               task=f"Block {arbio_data._reservation(code)['departureDate']} in the calendar for "
                                    f"{booking['flat_name']}: late check-out into the afternoon.")
    await tickets.add_event(tid, actor=actor, event_type="stay_change",
                            message=f"Confirmed: {_what(chk)}, EUR {chk.get('price_eur')}. Cleaning: {moved}. Payment link "
                                    "sent to the guest (simulated).", metadata={**chk, "state": "confirmed"})
    return {"ok": True, "approved": True, "cleaning": moved,
            "note": "Tell the guest it is confirmed, the price and that the payment link is on its way."}


async def tick(tickets: Any, booking_code: str, now: datetime, wake_worker) -> list[str]:
    """The guest gets an answer the same day, also when the partner did not answer."""
    done = []
    for rec in tickets.records.find("stay_change", booking_code, status="requested"):
        if rec["due_at"] and now >= datetime.fromisoformat(rec["due_at"]) and not rec["data"].get("unanswered_told"):
            tickets.records.update(rec["id"], unanswered_told=now.isoformat())
            await wake_worker(booking_code, {"kind": "stay_change_unanswered", "text": (
                f"The cleaning partner has not answered the {_what(rec['data']['chk']).lower()} today. Answer the guest "
                "today: not confirmed for now, with the standard time, and that we write again if it still works out.")})
            done.append("unanswered")
    return done


def ready_message(tickets: Any, booking_code: str, now: datetime, lang: str = "en") -> str | None:
    """Template 2, step 1: the departure cleaning is closed and no repair is planned in the flat today."""
    r = arbio_data._reservation(booking_code)
    if not r or r["arrivalDate"] != now.date().isoformat():
        return None
    repair_today = any(j["unitResourceId"] == r["unitResourceId"] and j["department"] == "maintenance"
                       and j["status"] == "not_started" and j["scheduledDate"] == r["arrivalDate"]
                       for j in arbio_data._pack()["cleaning_and_repairs"])
    if repair_today or tickets.records.find("repair_job", booking_code, status="open"):
        return None
    if tickets.records.find("ready_message", booking_code):
        return None
    tickets.records.add("ready_message", booking_code, status="sent", data={"at": now.isoformat()})
    text = READY_TEXT.get(lang, READY_TEXT["en"])
    return text["before_noon"] if now.hour < 12 else text["after_noon"]


READY_TEXT = {
    "en": {"before_noon": "Good news: your flat is ready from 12:00 today.", "after_noon": "Good news: your flat is ready, you can come now."},
    "de": {"before_noon": "Gute Nachricht: Ihre Wohnung ist heute ab 12:00 bereit.", "after_noon": "Gute Nachricht: Ihre Wohnung ist bereit, Sie können jetzt kommen."},
    "it": {"before_noon": "Buone notizie: l'appartamento è pronto da oggi alle 12:00.", "after_noon": "Buone notizie: l'appartamento è pronto, può venire adesso."},
    "fr": {"before_noon": "Bonne nouvelle : votre logement est prêt à partir de 12h00 aujourd'hui.", "after_noon": "Bonne nouvelle : votre logement est prêt, vous pouvez venir maintenant."},
    "es": {"before_noon": "Buenas noticias: su apartamento estará listo hoy a partir de las 12:00.", "after_noon": "Buenas noticias: su apartamento está listo, puede venir ya."},
    "pl": {"before_noon": "Dobra wiadomość: mieszkanie jest gotowe dziś od 12:00.", "after_noon": "Dobra wiadomość: mieszkanie jest gotowe, można przyjechać już teraz."},
}
