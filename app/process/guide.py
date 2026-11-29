"""HOW_WE_WORK.md as structured data: one source of truth for Mia's live prompt, her routing notes and the case worker.

Every template keeps the guide's numbering (T1..T11), its teams, its steps (written as what Mia does) and its "what
often goes wrong". `brief()` renders one template short enough for a voice agent; the steps are guidance for Mia's
own actions and are never read out to a guest. Where the code enforces a step, the step names the tool.
"""

from __future__ import annotations

from dataclasses import dataclass

RULES: tuple[tuple[str, str], ...] = (
    ("R1", "Fix first, compensate second: solve it yourself first; handing over is never the first step."),
    ("R2", "Hand work to a TEAM (assign_team_task), never to a named person; Guest Communication (you) stays "
           "responsible for the guest."),
    ("R3", "How fast: urgent at once, high within 2 h, medium the same working day, low within 24 h."),
    ("R4", "A case is done only when the fix is confirmed and the guest was told. A refund alone never closes it."),
    ("R5", "Compensation follows how bad and how long; within your limit you decide, above it Guest Experience, very "
           "large cases senior people and Finance. A review threat never changes the amount."),
    ("R6", "Owners talk only to Property Management: never contact an owner yourself; repairs over budget or changes "
           "to the flat need the owner's written consent via Property Management."),
    ("R7", "Nights and weekends: one night phone, Property Management on call for emergencies only; most other work "
           "waits until Monday. Promise only what the on-duty people can really do."),
)


@dataclass(frozen=True)
class Template:
    id: str
    number: int
    title: str
    teams: tuple[str, ...]
    steps: tuple[str, ...]
    pitfalls: tuple[str, ...] = ()
    not_settled: tuple[str, ...] = ()


TEMPLATES: dict[str, Template] = {t.id: t for t in (
    Template("late_checkout", 1, "Late check-out", ("Guest Communication", "cleaning partner"), (
        "check_stay_change late_checkout: the cleaning plan and the next arrival decide; promise nothing before.",
        "book_stay_change only REQUESTS it: the cleaning partner answers, and the guest gets the answer the same day, "
        "also when it is no.",
        "Into the afternoon only when nobody arrives that day: the day is blocked, the cleaning moves, payment link."),
        ("The cleaning must move with the check-out time, or the cleaner arrives while the guest is still there.",)),
    Template("early_checkin", 2, "Early check-in", ("Guest Communication", "cleaning partner"), (
        "check_stay_change early_checkin: the previous departure and its cleaning decide; answer the same day.",
        "When the cleaner closes the departure cleaning and no repair is planned, the guest gets the automatic "
        "message (before noon: ready from 12:00; after noon: come now)."),
        not_settled=("Free or paid is not settled at Arbio: the price is a setting, say it as the current price.",)),
    Template("extension", 3, "Stay longer", ("Guest Communication", "cleaning partner", "Central Ops"), (
        "check_stay_change extend: availability; if taken, offer the alternatives it returns. Answer the same day.",
        "Platform booking: the guest asks on the platform and Central Ops accepts it; otherwise a new booking by hand.",
        "The original departure cleaning is removed from the plan when the extension is confirmed."),
        ("An old departure cleaning left in the plan sends a cleaner in the middle of the stay.",)),
    Template("parking", 4, "Parking space", ("Guest Communication",), (
        "check_parking: if full, say so and recommend the nearest other garage it names.",
        "If free: hold_parking holds the space on the reservation number and sends a payment link.",
        "Access instructions only after the payment; no payment: one reminder, then the hold is released."),
        ("A booking before the payment lets the guest park without paying.",)),
    Template("item_request", 5, "Baby cot or another item", ("Guest Communication", "cleaning partner", "Guest Experience"), (
        "run_flat_action request_item: checks whether the building has it (storage room) and gives the cleaning "
        "partner a free job to bring it.",
        "Something essential that should have been in the flat: compensation is decided by Guest Experience on "
        "weekdays and by Guest Communication on weekends."),
        ("There is no reliable list of what each flat has; ask the right team.",)),
    Template("lockout", 6, "Cannot get in", ("Guest Communication", "Property Management", "cleaning partner", "Guest Experience"), (
        "A child locked inside or a medical need: emergency services (112) first.",
        "remote_unlock_door or reset_smart_lock_pin; stay with the guest until they say they are inside.",
        "If that fails: use_backup_key tells them where the backup key is; its job stays open until the key is back.",
        "Still no way in: Property Management on call or a locksmith, and offer_move MUST be offered; if the guest "
        "says no to the move, decline_move gives a full refund."),
        ("Some flats have no backup at all: then a move is the only way out.",)),
    Template("repair", 7, "Something broken", ("Guest Communication", "Property Management", "technician", "owner"), (
        "Try one safe remote fix with the guest first; dispatch_maintenance needs what you tried (tried).",
        "The repair job gets a type, a short description, a priority and a due date: urgent by the next day, less "
        "urgent after the guest leaves unless the guest agrees to a visit now.",
        "Visits are announced; if the guest says no, nobody enters (guest_agrees_visit=false).",
        "Property Management decides fix, postpone or replace within budget; over budget or a change to the flat "
        "needs the owner's written consent via Property Management (never contact the owner).",
        "Property Management checks the work and closes the job; the guest is asked if it is really fixed."),
        ("A job closed while the problem is still there is reopened.", "Weekends: non-urgent repairs wait until Monday.",
         "Technicians never promise guests dates or money: only you say the booked time.")),
    Template("wifi", 8, "Wifi does not work", ("Guest Communication", "Property Management", "technician"), (
        "1) Give the wifi name and password again.", "2) Router in the flat: restart it, enter the password again.",
        "3) Still down: the neighbouring flat's wifi where get_flat_details lists one.",
        "4) dispatch_maintenance for the local team (next working day, Monday on weekends).",
        "5) Compensation within your limit."),
        ("Not a same-day fix. More urgent for guests who work from the flat and stay three nights or more.",)),
    Template("unclean_flat", 9, "Flat not clean on arrival", ("Guest Communication", "cleaning partner", "Guest Experience"), (
        "Apologise once and ask the guest to send photos in the message thread on their reservation page.",
        "dispatch_housekeeping tells the cleaning partner; the partner decides: quick clean, move, or neither.",
        "Quick clean: a time when the flat is ready, a place for the luggage and a café tip nearby.",
        "Move possible: offer_move, closest flat, same building first; no to the move: full refund.",
        "Neither: full refund and the case goes to Guest Experience."),
        ("Never ask the guest to wait without saying until when.",)),
    Template("move", 10, "Move to another flat (also double bookings)",
             ("Guest Communication", "Guest Experience", "Property Management", "Central Ops", "cleaning partner"), (
        "Only when needed: fixable within 1 to 3 hours and usable means the guest stays.",
        "find_alternative_flats ranks: same building and type, same building equal or better, nearby same category, "
        "anywhere in the city; same guests and beds.",
        "hold_flat BEFORE you say anything to the guest; then offer_move: one option, an honest apology, any "
        "downgrade said clearly, and ask if they are happy to move.",
        "Yes: confirm_move moves the booking, new check-in details go out, Central Ops fixes both cleanings, the empty "
        "flat is blocked, Property Management is told. No: decline_move cancels and refunds.",
        "The case closes only when the guest confirms; no answer is not a yes."),
        ("No flat free: the guest may cancel the unused nights for free.", "Split a group only if they agree.",
         "A booking moved by hand stops the automatic messages: the new instructions are sent by hand."),
        ("How long the empty flat stays blocked, and whether a move may start before Guest Experience agrees.",)),
    Template("building_emergency", 11, "Building emergency at night or on a weekend",
             ("Guest Communication", "building management", "Property Management", "technician", "Guest Experience"), (
        "First ask whether anyone is in danger. Yes: the guest calls 112, and you call the Property Management lead on duty.",
        "Within minutes decide building (neighbours affected, water from the ceiling, lift, house door) or only this "
        "flat (check_wider_problem); only this flat is a normal repair.",
        "Open the case and give the guest a first message within 5 minutes: what happens next.",
        "Call the building management's emergency line (contact), log every call, update the guest at least every 30 min.",
        "No answer or plan in 15 min: call again. No plan in 60 min: the Property Management lead decides about money "
        "or a move.",
        "At the end of the night shift the case is marked solved, contained or open and handed over."),
        ("Nobody from Arbio or the cleaning partner touches heating, hot water, the lift or the building's wiring.",
         "A whole building's heating out at night: assume no fix before the morning.")),
)}

# Which templates belong to which routed problem type (app/playbooks.py), in the order they are most likely.
PATH_TEMPLATES: dict[str, tuple[str, ...]] = {
    "access_lockout": ("lockout",),
    "cleanliness_housekeeping": ("unclean_flat", "item_request"),
    "utilities_maintenance": ("repair", "wifi"),
    "building_emergency": ("building_emergency",),
    "safety_emergency": ("building_emergency",),
    "billing_refund_relocation": ("move", "late_checkout", "early_checkin", "extension", "parking"),
    "general_inquiry": ("parking", "late_checkout", "early_checkin", "item_request"),
    "noise_neighbor_dispute": (),
}


def rules_text() -> str:
    return "\n".join(f"- {text}" for _, text in RULES)


def brief(template_id: str) -> str:
    """One template as a short note: steps, then what often goes wrong and what is not settled."""
    t = TEMPLATES[template_id]
    parts = [f"Arbio process {t.number} ({t.title}; teams: {', '.join(t.teams)}): "
             + " ".join(f"({i}) {s}" for i, s in enumerate(t.steps, 1))]
    if t.pitfalls:
        parts.append("Watch out: " + " ".join(t.pitfalls))
    if t.not_settled:
        parts.append("Not settled at Arbio: " + " ".join(t.not_settled))
    return " ".join(parts)


def templates_for(path: str) -> tuple[str, ...]:
    return PATH_TEMPLATES.get(path, ())


def decision_criteria() -> dict[str, str]:
    """Decision 1 choice criteria: which template fits the guest's request (one extra question per evaluation)."""
    crit = {t.id: f"How we work {t.number}: {t.title}." for t in TEMPLATES.values()}
    crit["none"] = "None of these (noise, a general question, small talk)."
    return crit


def pick_template(path: str, answers: dict) -> str | None:
    """The template for this turn: Decision 1's process choice when it is confident, else the type's first one."""
    a = answers.get("process_template") or {}
    if a.get("choice") in TEMPLATES and float(a.get("confidence") or 0) >= 0.5:
        return a["choice"]
    return next(iter(templates_for(path)), None)
