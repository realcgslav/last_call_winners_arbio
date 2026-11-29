"""How fast (HOW_WE_WORK.md rule 3) and who works when (rule 7).

Priority levels follow the guide's four speeds. P0 is kept apart for acute danger (both are "urgent: at once"):

    P0_critical, P1_urgent  urgent   at once (5 / 15 minutes to the first action: our reading of "at once")
    P2_high                 high     within 2 hours
    P3_normal               medium   the same working day (end of Guest Communication's shift, 23:00)
    P4_low                  low      within 24 hours

Team hours come from the data pack (people.json, team entries). A team that works Mon-Fri never gets a weekend due
time: its task is due at the start of its next working day plus the priority's time. Property Management is on call
on weekends for emergencies only (P0/P1), so only those tasks are due on a weekend.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta

PRIORITIES = ("P0_critical", "P1_urgent", "P2_high", "P3_normal", "P4_low")
RANK = {p: i for i, p in enumerate(reversed(PRIORITIES))}   # P4_low 0 ... P0_critical 4
URGENT = ("P0_critical", "P1_urgent")
LEVEL = {"P0_critical": "urgent", "P1_urgent": "urgent", "P2_high": "high", "P3_normal": "medium", "P4_low": "low"}
AT_ONCE_MIN = {"P0_critical": 5, "P1_urgent": 15}
HIGH_MIN = 120
LOW_MIN = 24 * 60
NIGHT = (time(23, 0), time(7, 0))   # one person on the night phone; messages wait until 07:00


@dataclass(frozen=True)
class Hours:
    days: frozenset[int]          # 0 = Monday
    start: time
    end: time
    on_call_weekend: bool = False  # emergencies (P0/P1) also outside these hours on weekends


WEEKDAYS = frozenset(range(5))
EVERY_DAY = frozenset(range(7))
# people.json: guest_comm_de_at "07:00 to 23:00 every day"; property_management_de/_at "Mon to Fri 08:00 to 18:00,
# weekend on call for emergencies"; guest_experience "Mon to Fri 09:00 to 18:00"; central_ops "Mon to Sat 08:00 to
# 20:00"; finops "Mon to Fri 09:00 to 17:00"; cleaning partners "every day 10:00 to 18:00" (Vienna 09:00 to 17:00).
TEAM_HOURS: dict[str, Hours] = {
    "guest_communication": Hours(EVERY_DAY, time(7), time(23)),
    "property_management": Hours(WEEKDAYS, time(8), time(18), on_call_weekend=True),
    "guest_experience": Hours(WEEKDAYS, time(9), time(18)),
    "central_ops": Hours(frozenset(range(6)), time(8), time(20)),
    "finops": Hours(WEEKDAYS, time(9), time(17)),
    "cleaning_partner": Hours(EVERY_DAY, time(10), time(18)),
}


def level(priority: str | None) -> str:
    return LEVEL.get(priority or "", "medium")


def normalise(priority: str | None, default: str = "P3_normal") -> str:
    return priority if priority in PRIORITIES else default


def is_night(t: datetime) -> bool:
    return t.time() >= NIGHT[0] or t.time() < NIGHT[1]


def is_weekend(t: datetime) -> bool:
    return t.weekday() >= 5


def working(team: str, t: datetime, priority: str | None = None) -> bool:
    h = TEAM_HOURS.get(team, TEAM_HOURS["guest_communication"])
    if h.on_call_weekend and priority in URGENT and is_weekend(t):
        return True
    return t.weekday() in h.days and h.start <= t.time() < h.end


def next_start(team: str, t: datetime) -> datetime:
    """The next moment the team works (t itself when it works now)."""
    h = TEAM_HOURS.get(team, TEAM_HOURS["guest_communication"])
    for d in range(8):
        day = (t + timedelta(days=d)).date()
        if day.weekday() not in h.days:
            continue
        start = datetime.combine(day, h.start, t.tzinfo)
        end = datetime.combine(day, h.end, t.tzinfo)
        if d == 0 and t < end:
            return max(t, start)
        if d > 0:
            return start
    return t


def end_of_working_day(team: str, t: datetime) -> datetime:
    h = TEAM_HOURS.get(team, TEAM_HOURS["guest_communication"])
    s = next_start(team, t)
    return datetime.combine(s.date(), h.end, t.tzinfo)


def sla_due(priority: str | None, now: datetime, team: str = "guest_communication") -> datetime:
    """When the first real action on a case (or a team's task) is due, by the guide's four speeds."""
    p = normalise(priority)
    if p in URGENT:
        start = now if working(team, now, p) else next_start(team, now)
        return start + timedelta(minutes=AT_ONCE_MIN[p])
    if p == "P2_high":
        return next_start(team, now) + timedelta(minutes=HIGH_MIN)
    if p == "P3_normal":
        return end_of_working_day(team, now)
    return max(now + timedelta(minutes=LOW_MIN), next_start(team, now + timedelta(minutes=LOW_MIN)))


def sla_minutes(priority: str | None, now: datetime) -> int:
    """The case's SLA for the board, from Guest Communication's view (they own the guest)."""
    return max(1, int((sla_due(priority, now) - now).total_seconds() // 60))


def due_label(t: datetime) -> str:
    """'Mon 30.11. 11:00': the format the case worker's due parser and the guest timeline read."""
    return t.strftime("%a %d.%m. %H:%M")


def task_due(team: str, priority: str | None, now: datetime) -> str:
    return due_label(sla_due(priority, now, team))


def weekend_decider(now: datetime) -> str:
    """Decisions the guide gives to Guest Experience on weekdays and to Guest Communication on weekends (template 5)."""
    return "guest_communication" if is_weekend(now) else "guest_experience"


def night_promise(now: datetime) -> str:
    """What can honestly be promised now (rule 7): the night phone and on-call Property Management only."""
    if is_night(now):
        return ("Night: one colleague on the night phone, Property Management on call for emergencies only. Promise a "
                "technician only for an emergency; everything else is planned from 07:00, Monday for Mon-Fri teams.")
    if is_weekend(now):
        return ("Weekend: Property Management on call for emergencies only, Guest Experience and FinOps back on Monday; "
                "non-urgent repairs and approvals wait until Monday.")
    return ""


CHASE_EVERY = {"P0_critical": 15, "P1_urgent": 15, "P2_high": 30, "P3_normal": 120, "P4_low": 24 * 60}
MAX_CHASES = 4


def chase_interval(priority: str | None) -> timedelta:
    """How long after a task is due (and after each chase) it is chased again: no answer within 15 minutes means
    call again on an urgent case (template 11, step 5)."""
    return timedelta(minutes=CHASE_EVERY[normalise(priority)])
