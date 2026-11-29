"""Hand over to a team, not a person (HOW_WE_WORK.md rule 2), and the on-duty roles of the data pack (rule 7).

A live conversation that needs a person goes to the Guest Communication colleague on shift (the night phone at
night); Guest Communication stays the owner of the guest and of the case. Danger means: the guest calls the
emergency services and Guest Communication calls the Property Management lead on duty (template 11, step 1). The
roles come from the data pack's team entries (people.json): no invented names.
"""

from __future__ import annotations

import re
from datetime import datetime

from app.process import sla

TEAM_LABEL = {
    "guest_communication": "Guest Communication",
    "property_management": "Property Management",
    "cleaning_partner": "the cleaning partner",
    "guest_experience": "Guest Experience",
    "central_ops": "Central Ops",
    "finops": "FinOps",
}
# Older queue names (decision log rows, the dashboard takeover) map onto the teams.
LEGACY_QUEUES = {"Senior Guest Relations": "guest_communication", "Emergency Duty Desk": "property_management"}
OWNER_TEAM = "Guest Communication"


def team_of(queue: str | None) -> str:
    q = queue or "guest_communication"
    return LEGACY_QUEUES.get(q, q if q in TEAM_LABEL else "guest_communication")


def duty_role(team: str, now: datetime) -> str:
    """The on-duty role that takes the conversation now, as the guest may hear it (before the brackets)."""
    if team == "property_management":
        when = "on call" if sla.is_weekend(now) or not sla.working(team, now) else "on duty"
        return f"the Property Management lead {when} (Property Management)"
    if sla.is_night(now):
        return "a colleague on the Guest Communication night phone (Guest Communication)"
    return "a colleague from Guest Communication (on shift)"


OWNER_RE = re.compile(r"\b(owner|eigent(ü|ue)mer|vermieter|landlord|landlady|propri(é|e)taire|propietari|proprietari|"
                      r"w(ł|l)a(ś|s)ciciel)", re.I)
OWNER_REFUSAL = ("Owners talk only to Property Management (Arbio rule 6): do not contact the owner. Give "
                 "property_management a task (assign_team_task) with what the owner must decide or consent to in writing.")


def is_owner(who: str) -> bool:
    return bool(OWNER_RE.search(who or ""))
