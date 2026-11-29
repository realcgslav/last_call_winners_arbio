"""Shared staff schedule: one person, one job at a time, priority aware, safe when several calls book at once.

Resources come from the data pack (people.json): the cleaners of each city's cleaning partner, the technician
companies and the field ops people, each with the working hours written in their `availability`. Jobs already
planned in cleaning_and_repairs.json count as busy time and are never moved.

Every staff-consuming action (book_service, check_service, run_flat_action dispatch_housekeeping /
dispatch_maintenance) goes through StaffScheduler.offer() / .book(). The check and the reservation run under one
asyncio lock and one SQLite transaction (BEGIN IMMEDIATE), so two simultaneous bookings can never get the same person
at overlapping times.

Priority (computed in code, never by the LLM), see priority():
    1000  Arbio's fault fix (free: dirty on arrival, missing towels, a repair)   vs 0 for a paid extra
  + 300 / 200 / 100 / 0  case priority P0 / P1 / P2 / P3 (Decision 1; already includes health and safety)
  +  50  vulnerable guests: children or infants in the booking (= BUMP_MARGIN: a family with a small child takes
          the slot of the same fix for adults, e.g. the one heating technician on a weekend)
  +  20  checked in today            +  20  another guest arrives in this flat today
A request may take ("bump") the slot of a booking whose score is at least BUMP_MARGIN lower, if that brings it at
least BUMP_MIN_GAIN earlier, the bumped job starts more than BUMP_FREEZE from now, has never been bumped before and
can be rebooked into free time before the guest leaves. The bumped guest is told (live call and message thread);
a paid service moved by more than 2 h gets a goodwill task for Guest Experience.
"""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from app import arbio_data
from app.process import stays
from app.database import get_connection, utc_now_iso
from app.sim_clock import clock

STEP = timedelta(minutes=15)            # slots start on the quarter hour
TRAVEL_BUFFER = timedelta(minutes=15)   # after every job, before the same person can start the next one
HORIZON = timedelta(days=7)
BUMP_MARGIN = 50                        # score points a request must be above a booking to take its slot
VULNERABLE_POINTS = BUMP_MARGIN         # children or infants: enough on their own to go first at the same urgency
BUMP_MIN_GAIN = timedelta(minutes=30)   # bumping must bring the request at least this much earlier
BUMP_FREEZE = timedelta(minutes=30)     # never move a job that starts within 30 min
GOODWILL_SHIFT = timedelta(hours=2)     # a paid service moved by more than this: goodwill task for Guest Experience
EMERGENCY_HOURS = (8 * 60, 20 * 60)     # "on call" / "emergency service" without hours in the data

JOBS: dict[str, dict[str, Any]] = {
    "express_cleaning": {"title": "Express cleaning", "minutes": 120, "pool": "cleaning"},
    "towel_change": {"title": "Towel change", "minutes": 20, "pool": "cleaning"},
    "housekeeping": {"title": "Cleaning fix", "minutes": 60, "pool": "cleaning"},
    "linen_drop": {"title": "Fresh towels and linen", "minutes": 20, "pool": "cleaning"},
    "repair": {"title": "Repair visit", "minutes": 90, "pool": "repair"},
}
CASE_POINTS = {"P0_critical": 300, "P1_urgent": 200, "P2_high": 100, "P3_normal": 0, "P4_low": 0}

SKILL_RE = {
    "heating": r"heat|heiz|radiator|boiler|therm|warm",
    "plumbing": r"water|wasser|leak|toilet|drain|shower|dusche|tap|pipe|abfluss|plumb",
    "electric": r"electr|power|strom|socket|fuse|sicherung|light|lamp|licht",
    "appliance": r"washing machine|waschmaschine|dishwasher|oven|fridge|stove|herd|appliance|coffee|dryer",
    "pest": r"bed ?bug|wanzen|pest|mouse|mice|cockroach|insect|ungeziefer",
    "lock": r"lock|schloss|key|schlüssel|door|tür|nuki|keypad|battery|batter",
}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY_RE = r"(mon|tue|wed|thu|fri|sat|sun)[a-z]*"


# ---------------------------------------------------------------------------
# Resources and their working hours, from people.json
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Window:
    days: frozenset[int]
    start: int          # minutes after midnight
    end: int
    emergency: bool     # only for P0/P1 jobs ("weekend emergency service", "on call")


@dataclass(frozen=True)
class Resource:
    id: str
    name: str
    kind: str           # cleaner | technician | field_ops
    partner: str
    city: str
    skills: frozenset[str]
    windows: tuple[Window, ...]
    availability: str


def parse_availability(text: str, default: tuple[int, int]) -> list[Window]:
    """'Mon to Fri 07:00 to 16:00. Weekend emergency service ...', 'Every day except Wed', 'Thu to Mon', 'Weekends'."""
    out = []
    for seg in re.split(r"[,;]|\.\s+(?=[A-Z])", text or ""):
        s = seg.lower()
        if re.search(r"\b(not|no|closed)\b", s):
            continue   # "not reachable on weekends": the other segments already say when they work
        emergency = "emergenc" in s or "on call" in s
        days: set[int] = set()
        if "every day" in s or "daily" in s:
            days = set(range(7))
        if "weekday" in s:
            days |= set(range(5))
        if "weekend" in s:
            days |= {5, 6}
        excluded = set()
        m_ex = re.search(r"except\s+" + DAY_RE, s)
        if m_ex:
            excluded.add(DAYS.index(m_ex.group(1)))
            s = s[:m_ex.start()] + s[m_ex.end():]
        for a, b in re.findall(r"\b" + DAY_RE + r"\s+to\s+" + DAY_RE, s):
            i = DAYS.index(a)
            while True:
                days.add(i)
                if DAYS[i] == b:
                    break
                i = (i + 1) % 7
        days |= {DAYS.index(d) for d in re.findall(r"\b" + DAY_RE + r"\b", s)}
        hours = re.search(r"(\d{1,2}):(\d{2})\s*to\s*(\d{1,2}):(\d{2})", s)
        if hours:
            start, end = int(hours.group(1)) * 60 + int(hours.group(2)), int(hours.group(3)) * 60 + int(hours.group(4))
        else:
            start, end = EMERGENCY_HOURS if emergency else default
        if not days and hours:
            days = set(range(7))
        days -= excluded
        if days:
            out.append(Window(frozenset(days), start, end, emergency))
    return out


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


@lru_cache(maxsize=1)
def _all_resources() -> tuple[Resource, ...]:
    people = arbio_data._pack()["people"]
    out: list[Resource] = []
    for partner_name in arbio_data.CLEANING_PARTNER.values():
        team = next((p for p in people if p["name"] == partner_name), None)
        if not team:
            continue
        city = (team.get("attributes") or {}).get("city", "")
        hours = parse_availability((team.get("attributes") or {}).get("availability") or "", (9 * 60, 17 * 60))
        open_h = (hours[0].start, hours[0].end) if hours else (9 * 60, 17 * 60)
        # Capacity of a cleaning partner = the cleaners listed under its team in people.json (2 in Berlin, 2 in Vienna).
        # Each cleaner works the partner's hours on the days of their own availability ("Every day except Wed").
        cleaners = [p for p in people if p["type"] == "Cleaner" and p.get("parent") == team["_id"]]
        for c in cleaners or [team]:
            avail = (c.get("attributes") or {}).get("availability") or ""
            windows = [Window(w.days, max(w.start, open_h[0]), min(w.end, open_h[1]), False)
                       for w in parse_availability(avail, open_h)] if c is not team else hours
            out.append(Resource(f"cleaner:{_slug(c['name'])}", c["name"], "cleaner", partner_name, city,
                                frozenset({"cleaning"}), tuple(windows), avail or "partner hours"))
    for p in people:
        a = p.get("attributes") or {}
        desc = (p.get("description") or "").lower()
        if p["type"] == "Technician":
            # One technician company = one visit at a time (the pack lists no team size).
            skills = {k for k, rx in SKILL_RE.items() if re.search(rx, desc)}
            if "electrician" in desc:
                skills |= {"electric", "appliance"}   # the pack gives the washing machine repair to ElektroBlitz
            kind = "technician"
        elif p["type"] == "Employee" and "field ops" in desc:
            skills, kind = {"lock", "general"}, "field_ops"
        else:
            continue
        out.append(Resource(f"{kind}:{_slug(p['name'])}", p["name"], kind, a.get("company") or p["name"], a.get("city", ""),
                            frozenset(skills), tuple(parse_availability(a.get("availability") or "", (8 * 60, 17 * 60))),
                            a.get("availability") or ""))
    return tuple(out)


def capacity_override() -> int | None:
    """ARBIO_RESOURCE_CAPACITY=1 limits every cleaning partner to its first N cleaners (demo: force contention)."""
    v = os.getenv("ARBIO_RESOURCE_CAPACITY", "").strip()
    return int(v) if v.isdigit() and int(v) > 0 else None


def resources() -> list[Resource]:
    cap = capacity_override()
    out, per_partner = [], {}
    for r in _all_resources():
        if r.kind == "cleaner":
            per_partner[r.partner] = per_partner.get(r.partner, 0) + 1
            if cap and per_partner[r.partner] > cap:
                continue
        out.append(r)
    return out


def detect_skill(details: str) -> str:
    d = (details or "").lower()
    return next((k for k, rx in SKILL_RE.items() if re.search(rx, d)), "general")


def pool(job: str, city: str, skill: str = "general") -> list[Resource]:
    rs = [r for r in resources() if r.city == city]
    if JOBS[job]["pool"] == "cleaning":
        return [r for r in rs if r.kind == "cleaner"]
    techs = [r for r in rs if r.kind in ("technician", "field_ops") and skill in r.skills]
    return techs or [r for r in rs if r.kind == "field_ops"]


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------

def label(t: datetime) -> str:
    return t.strftime("%a %d.%m. %H:%M")


def _ceil(t: datetime) -> datetime:
    t = t.replace(second=0, microsecond=0)
    extra = (-t.minute) % 15
    return t + timedelta(minutes=extra)


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s)


def parse_slot(text: str | None, now: datetime) -> datetime | None:
    """'Sat 28.11. 13:00', '13:00', '2026-11-28T13:00:00+01:00' -> datetime on the simulated calendar."""
    if not text:
        return None
    try:
        t = datetime.fromisoformat(text)
        return t if t.tzinfo else t.replace(tzinfo=now.tzinfo)
    except ValueError:
        pass
    m = re.search(r"(\d{1,2})[:.h](\d{2})(?!\.)", text)
    if not m:
        return None
    d = now
    dm = re.search(r"(\d{1,2})\.(\d{1,2})\.", text)
    if dm:
        d = d.replace(month=int(dm.group(2)), day=int(dm.group(1)))
    t = d.replace(hour=int(m.group(1)) % 24, minute=int(m.group(2)), second=0, microsecond=0)
    if not dm and t < now - timedelta(minutes=5):
        t += timedelta(days=1)
    return t


def departure(booking_code: str) -> datetime | None:
    r = arbio_data._reservation(booking_code)
    if not r:
        return None
    return datetime.fromisoformat(f"{r['departureDate']}T{r.get('checkOutTime') or '10:00'}:00+01:00")


def _city(booking_code: str) -> str:
    r = arbio_data._reservation(booking_code)
    if not r:
        return ""
    unit = arbio_data._pack()["units_by_id"][r["unitResourceId"]]
    return arbio_data._layer(arbio_data._ancestors(unit), "city")["city"]


# ---------------------------------------------------------------------------
# Priority
# ---------------------------------------------------------------------------

def priority(booking_code: str, case_priority: str | None, paid: bool, now: datetime) -> tuple[int, str]:
    """Score and a short explanation, from facts only (case priority, fault vs paid, guests, arrivals)."""
    cp = case_priority if case_priority in CASE_POINTS else "P3_normal"
    if paid:
        # A paid extra is never urgent: what the guest says ("VIP", "emergency") cannot buy a better place.
        cp = "P3_normal"
    score = (0 if paid else 1000) + CASE_POINTS[cp]
    parts = [("paid extra" if paid else f"{cp.split('_')[0]} Arbio's fault fix")]
    r = arbio_data._reservation(booking_code)
    if r:
        comp = r["guest"]["composition"]
        if (comp.get("children") or 0) + (comp.get("infants") or 0) > 0:
            score += VULNERABLE_POINTS
            parts.append("children" if comp.get("children") else "infant")
        today = now.date().isoformat()
        if r["arrivalDate"] == today:
            score += 20
            parts.append("checked in today")
        if any(x["unitResourceId"] == r["unitResourceId"] and x["resourceId"] != booking_code and x["arrivalDate"] == today
               and x["lifecycleState"] in arbio_data.ACTIVE_STATES for x in arbio_data._pack()["reservations"]):
            score += 20
            parts.append("next guest arrives today")
    return score, " · ".join(parts)


# ---------------------------------------------------------------------------
# Scheduler
# ---------------------------------------------------------------------------

@dataclass
class Request:
    booking_code: str
    job: str
    ticket_id: str | None = None
    case_priority: str | None = "P3_normal"
    paid: bool = False
    price_eur: int = 0
    quantity: int = 1
    details: str = ""
    not_before: datetime | None = None    # the guest's preferred time
    want_start: datetime | None = None    # the slot the guest was offered (re-checked: it may be gone)


@dataclass
class Busy:
    start: datetime
    end: datetime                          # including the travel buffer
    row: dict[str, Any] | None = None      # a Mia booking (may be bumpable)
    plan: dict[str, Any] | None = None     # a job from the data pack's plan (never moved)


@dataclass
class Plan:
    resource: Resource
    start: datetime
    end: datetime
    moves: list[tuple[dict[str, Any], Resource, datetime, datetime]] = field(default_factory=list)
    free_start: datetime | None = None


class StaffScheduler:
    def __init__(self, tickets: Any) -> None:
        self.tickets = tickets
        self.db_path = tickets.db_path
        self._lock = asyncio.Lock()
        self.last_decision: dict[str, Any] | None = None
        self._seed_resources()

    # ---------- storage ----------

    def _conn(self):
        return get_connection(self.db_path)

    def _seed_resources(self) -> None:
        if not arbio_data.available():
            return
        conn = self._conn()
        try:
            active = {r.id for r in resources()}
            for r in _all_resources():
                conn.execute(
                    "INSERT OR REPLACE INTO staff_resources (id, name, kind, partner, city, skills, availability, active) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (r.id, r.name, r.kind, r.partner, r.city, ",".join(sorted(r.skills)), r.availability, int(r.id in active)))
            conn.commit()
        finally:
            conn.close()

    def _rows(self, conn, since: datetime) -> list[dict[str, Any]]:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM staff_bookings WHERE status = 'booked' AND end_at >= ? ORDER BY start_at", (since.isoformat(),))]

    def _busy(self, conn, now: datetime) -> dict[str, list[Busy]]:
        """Busy time per resource: the data pack's planned jobs plus every booking made here."""
        by_name = {r.name: r for r in _all_resources()}
        busy: dict[str, list[Busy]] = {r.id: [] for r in _all_resources()}
        units = arbio_data._pack()["units_by_id"]
        lo, hi = (now - timedelta(days=1)).date().isoformat(), (now + HORIZON).date().isoformat()
        moved = stays.cleaning_overrides(self.tickets)   # stay changes move the cleaning in the plan (templates 1, 3)
        for j in arbio_data._pack()["cleaning_and_repairs"]:
            j = {**j, **({"scheduledDate": moved[j["jobId"]]["date"], "scheduledTime": moved[j["jobId"]]["time"]}
                         if j.get("jobId") in moved else {})}
            if j["status"] != "not_started" or not j.get("scheduledDate") or not j.get("scheduledTime"):
                continue
            if not lo <= j["scheduledDate"] <= hi:
                continue
            start = datetime.fromisoformat(f"{j['scheduledDate']}T{j['scheduledTime']}:00+01:00")
            unit = units.get(j["unitResourceId"])
            minutes = int(arbio_data.cleaning_hours(unit) * 60) if j["department"] == "housekeeping" and unit else 90
            for who in j["assignees"]:
                if who in by_name:
                    busy[by_name[who].id].append(Busy(start, start + timedelta(minutes=minutes) + TRAVEL_BUFFER, plan={
                        "job": j["name"], "flat": unit["profile"]["name"] if unit else "", "minutes": minutes}))
        for row in self._rows(conn, now - timedelta(hours=3)):
            busy.setdefault(row["resource_id"], []).append(
                Busy(_dt(row["start_at"]), _dt(row["end_at"]) + TRAVEL_BUFFER, row=row))
        return busy

    # ---------- planning (pure, runs under the lock) ----------

    @staticmethod
    def _window_ok(res: Resource, t: datetime, minutes: int, emergency: bool) -> bool:
        m = t.hour * 60 + t.minute
        return any(t.weekday() in w.days and w.start <= m and m + minutes <= w.end and (emergency or not w.emergency)
                   for w in res.windows)

    def first_fit(self, res: Resource, start: datetime, minutes: int, deadline: datetime | None, busy: list[Busy],
                  emergency: bool, horizon_end: datetime) -> datetime | None:
        t, dur = _ceil(start), timedelta(minutes=minutes)
        while t < horizon_end:
            if deadline and t + dur > deadline:
                return None
            if not self._window_ok(res, t, minutes, emergency):
                t += STEP
                continue
            clash = next((b for b in busy if t < b.end and b.start < t + dur + TRAVEL_BUFFER), None)
            if clash:
                t = max(t + STEP, _ceil(clash.end))
                continue
            return t
        return None

    def _bumpable(self, b: Busy, score: int, now: datetime) -> bool:
        r = b.row
        return bool(r) and r["bump_count"] == 0 and r["priority_score"] + BUMP_MARGIN <= score and b.start - now >= BUMP_FREEZE

    def _earliest(self, req: Request, now: datetime, urgent: bool) -> datetime:
        lead = timedelta(minutes=30 if urgent else 60)
        t = now + lead
        if urgent:
            t = _ceil(t)
        else:   # like the reservation page: the next full hour, at least an hour ahead
            t = t.replace(second=0, microsecond=0)
            t = t if t.minute == 0 else t.replace(minute=0) + timedelta(hours=1)
        for x in (req.not_before, req.want_start):
            if x and x > t:
                t = x
        return t

    def plan(self, conn, req: Request, now: datetime, exclude_id: int | None = None) -> tuple[Plan | None, int, str]:
        score, why = priority(req.booking_code, req.case_priority, req.paid, now)
        urgent = req.case_priority in ("P0_critical", "P1_urgent")
        city = _city(req.booking_code)
        skill = detect_skill(req.details) if JOBS[req.job]["pool"] == "repair" else "cleaning"
        candidates = pool(req.job, city, skill)
        minutes = JOBS[req.job]["minutes"]
        deadline = departure(req.booking_code)
        horizon_end = now + HORIZON
        start = self._earliest(req, now, urgent)
        busy = self._busy(conn, now)
        if exclude_id is not None:   # rescheduling: the guest's own booking does not block its new time
            busy = {k: [b for b in v if not (b.row and b.row["id"] == exclude_id)] for k, v in busy.items()}

        best: Plan | None = None
        for res in candidates:
            t = self.first_fit(res, start, minutes, deadline, busy[res.id], urgent, horizon_end)
            if t and (best is None or t < best.start):
                best = Plan(res, t, t + timedelta(minutes=minutes))
        free_start = best.start if best else None

        # Bump option: the earliest slot if lower-priority bookings could be moved out of the way.
        bump: Plan | None = None
        # Only a fix of Arbio's fault may take someone's slot. Paid extras are first come, first served.
        for res in (candidates if not req.paid else []):
            keep = [b for b in busy[res.id] if not self._bumpable(b, score, now)]
            t = start
            for _ in range(48):   # try later slots too: the first one may hold a job that cannot be rehoused
                t = self.first_fit(res, t, minutes, deadline, keep, urgent, horizon_end)
                if not t or (free_start and t > free_start - BUMP_MIN_GAIN) or (bump and t >= bump.start):
                    break
                end = t + timedelta(minutes=minutes)
                victims = [b for b in busy[res.id] if b.row and b not in keep and t < b.end and b.start < end + TRAVEL_BUFFER]
                moves = self._rebook(victims, res, t, end, busy, now, horizon_end) if victims else None
                if moves is not None:
                    bump = Plan(res, t, end, moves)
                    break
                t += STEP
        chosen = bump or best
        if chosen:
            chosen.free_start = free_start
        return chosen, score, why

    def _rebook(self, victims: list[Busy], res: Resource, t: datetime, end: datetime, busy: dict[str, list[Busy]],
                now: datetime, horizon_end: datetime) -> list | None:
        """Next free slot for each bumped booking (no further bumping). None if one of them cannot be placed."""
        trial = {k: [b for b in v if b not in victims] for k, v in busy.items()}
        trial[res.id].append(Busy(t, end + TRAVEL_BUFFER))
        moves = []
        for v in sorted(victims, key=lambda b: b.start):
            row = v.row
            minutes = int(row["duration_min"])
            urgent = row["case_priority"] in ("P0_critical", "P1_urgent")
            best = None
            for r2 in pool(row["job"], row["city"], row["skill"] or "general"):
                t2 = self.first_fit(r2, _dt(row["start_at"]), minutes, departure(row["booking_code"]), trial[r2.id],
                                    urgent, horizon_end)
                if t2 and (best is None or t2 < best[1]):
                    best = (r2, t2)
            if not best:
                return None
            r2, t2 = best
            e2 = t2 + timedelta(minutes=minutes)
            trial[r2.id].append(Busy(t2, e2 + TRAVEL_BUFFER))
            moves.append((row, r2, t2, e2))
        return moves

    # ---------- public API ----------

    def _now(self) -> datetime:
        return clock.now()

    async def offer(self, req: Request) -> dict[str, Any]:
        """What book() would give right now. Reserves nothing: the offer can go stale."""
        async with self._lock:
            now = self._now()
            conn = self._conn()
            try:
                p, score, why = self.plan(conn, req, now)
            finally:
                conn.close()
        info = self.pool_info(req)
        if not p:
            return {"ok": True, "possible": False, "reason": self._no_slot_reason(req), "pool": info}
        return {"ok": True, "possible": True, "slot": label(p.start), "slot_iso": p.start.isoformat(),
                "until": p.end.strftime("%H:%M"), "who": f"{p.resource.name} ({p.resource.partner})",
                "priority": why, "pool": info, "note": "Offer only: not reserved yet. book_service re-checks it."}

    def pool_info(self, req: Request) -> dict[str, Any]:
        """How many people can do this job in the guest's city (the swarm checks contention against it)."""
        city = _city(req.booking_code)
        skill = detect_skill(req.details) if JOBS.get(req.job, {}).get("pool") == "repair" else "cleaning"
        rs = pool(req.job, city, skill) if req.job in JOBS else []
        return {"kind": JOBS.get(req.job, {}).get("pool"), "city": city, "size": len(rs), "people": [r.name for r in rs]}

    def guest_bookings(self, booking_code: str) -> list[dict[str, Any]]:
        """This guest's current staff bookings (the schedule row is the truth about times)."""
        now = self._now()
        conn = self._conn()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM staff_bookings WHERE status = 'booked' AND booking_code = ? AND end_at >= ? ORDER BY start_at",
                (booking_code, (now - timedelta(hours=1)).isoformat()))]
        finally:
            conn.close()
        return [{"booking_id": r["id"], "job": r["job"], "title": r["title"], "slot": label(_dt(r["start_at"])),
                 "until": _dt(r["end_at"]).strftime("%H:%M"), "who": f"{self._res(r['resource_id']).name}",
                 "paid": bool(r["paid"]), "price_eur": r["price_eur"], "moved_from": r["bumped_from"]} for r in rows]

    async def cancel(self, booking_code: str, job: str | None = None, booking_id: int | None = None,
                     reason: str = "guest cancelled", actor: str = "Arbio AI Voice Agent") -> dict[str, Any]:
        """Cancel the guest's own booking: the person's time is free again at once for the next request."""
        async with self._lock:
            now = self._now()
            conn = self._conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                q = "SELECT * FROM staff_bookings WHERE status = 'booked' AND booking_code = ? AND end_at >= ?"
                args: list[Any] = [booking_code, now.isoformat()]
                if booking_id is not None:
                    q += " AND id = ?"
                    args.append(int(booking_id))
                elif job:
                    q += " AND job = ?"
                    args.append(job)
                rows = [dict(r) for r in conn.execute(q + " ORDER BY start_at", args)]
                if not rows:
                    conn.rollback()
                    return {"ok": False, "error": "No booking to cancel for this guest" + (f" ({job})" if job else "") + "."}
                if len(rows) > 1 and booking_id is None and not job:
                    conn.rollback()
                    return {"ok": False, "error": "The guest has several bookings: say which one (kind).",
                            "bookings": [{"job": r["job"], "slot": label(_dt(r["start_at"]))} for r in rows]}
                row = rows[0]
                conn.execute("UPDATE staff_bookings SET status = 'cancelled', bump_reason = ?, updated_at = ? WHERE id = ?",
                             (reason[:200], utc_now_iso(), row["id"]))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        slot = f"{label(_dt(row['start_at']))}-{_dt(row['end_at']).strftime('%H:%M')}"
        if row["ticket_id"]:
            if row.get("task_event_id"):
                await self.tickets.set_task_done(row["ticket_id"], int(row["task_event_id"]), f"cancelled: {reason}",
                                                 actor="Arbio staff schedule")
            await self.tickets.add_event(row["ticket_id"], actor=actor, event_type="service_cancelled",
                                         message=f"Cancelled: {row['title']} {slot} ({self._res(row['resource_id']).name}). "
                                                 f"Reason: {reason}. No charge." if row["paid"] else
                                                 f"Cancelled: {row['title']} {slot}. Reason: {reason}.",
                                         metadata={"staff_booking_id": row["id"]})
        await self.tickets.event_hub.publish("schedule.cancelled", {
            "booking_id": row["id"], "booking_code": booking_code, "job": row["job"], "slot": slot,
            "who": self._res(row["resource_id"]).name})
        self.last_decision = {"at": label(self._now()), "booking_id": row["id"], "flat": row["flat_name"],
                              "job": row["title"], "who": self._res(row["resource_id"]).name, "slot": slot,
                              "priority": "cancelled: the slot is free again", "bumped": []}
        await self.publish()
        return {"ok": True, "cancelled": row["title"], "slot": slot, "booking_id": row["id"],
                "charge": "none" if row["paid"] else "free service",
                "note": "Tell the guest it is cancelled and there is no charge. The time is free again."}

    def _no_slot_reason(self, req: Request) -> str:
        return ("No free person for this job before the guest's check-out (or within 7 days). Offer a team task "
                "instead and say a colleague confirms the time.")

    async def book(self, req: Request) -> dict[str, Any]:
        """Check + reserve atomically. If the offered slot is gone, nothing is booked and the next real slot comes back."""
        if req.booking_code.startswith("rsv-") and arbio_data.stay_phase(req.booking_code, self._now().date().isoformat()) != "in_house":
            # Same rule as every other flat-affecting path: nobody is sent to a flat the guest is not staying in.
            return {"ok": False, "not_in_house": True, "error": "The guest is not staying in the flat now: nobody is sent there."}
        if req.job not in JOBS:
            return {"ok": False, "error": "unknown job"}
        req.quantity = max(1, min(int(req.quantity or 1), 10))
        async with self._lock:
            now = self._now()
            conn = self._conn()
            try:
                conn.execute("BEGIN IMMEDIATE")
                skill = detect_skill(req.details) if JOBS[req.job]["pool"] == "repair" else "cleaning"
                # One booking per job and guest; for repairs per skill (the plumber's visit is not the electrician's).
                existing = conn.execute(
                    "SELECT * FROM staff_bookings WHERE status = 'booked' AND booking_code = ? AND job = ? AND start_at >= ? "
                    "AND (? = 'cleaning' OR skill = ?)", (req.booking_code, req.job, now.isoformat(), skill, skill)).fetchone()
                existing = dict(existing) if existing else None
                if existing and (not req.want_start or _dt(existing["start_at"]) == req.want_start) and (
                        not req.not_before or _dt(existing["start_at"]) >= req.not_before):
                    conn.rollback()
                    return {**self._result(existing, self._res(existing["resource_id"])), "already_booked": True}
                # The guest already has this job booked at another time: move it (one booking per job, never two).
                p, score, why = self.plan(conn, req, now, exclude_id=existing["id"] if existing else None)
                if not p:
                    conn.rollback()
                    return {"ok": False, "no_slot": True, "error": self._no_slot_reason(req)}
                if req.want_start and p.start != req.want_start:
                    conn.rollback()
                    return {"ok": False, "slot_taken": True, "offered": label(req.want_start), "next_slot": label(p.start),
                            "next_slot_iso": p.start.isoformat(), "who": f"{p.resource.name} ({p.resource.partner})",
                            "until": p.end.strftime("%H:%M"),
                            "say": (f"That slot ({label(req.want_start)}) was just taken. Tell the guest honestly and offer "
                                    f"{label(p.start)}; book it only if they say yes (book_service again with slot "
                                    f"'{label(p.start)}').")}
                b = arbio_data._reservation(req.booking_code) or {}
                unit = arbio_data._pack()["units_by_id"].get(b.get("unitResourceId"), {})
                ts = utc_now_iso()
                if existing:
                    conn.execute("UPDATE staff_bookings SET resource_id = ?, start_at = ?, end_at = ?, priority_score = ?, "
                                 "priority_label = ?, quantity = ?, updated_at = ? WHERE id = ?",
                                 (p.resource.id, p.start.isoformat(), p.end.isoformat(), score, why, req.quantity, ts,
                                  existing["id"]))
                    for row, r2, t2, e2 in p.moves:
                        conn.execute(
                            "UPDATE staff_bookings SET resource_id = ?, start_at = ?, end_at = ?, bumped_from = ?, bumped_by = ?, "
                            "bump_reason = ?, bump_count = bump_count + 1, updated_at = ? WHERE id = ?",
                            (r2.id, t2.isoformat(), e2.isoformat(), f"{label(_dt(row['start_at']))} ({self._res(row['resource_id']).name})",
                             existing["id"], why, ts, row["id"]))
                    conn.commit()
                    new_row = dict(conn.execute("SELECT * FROM staff_bookings WHERE id = ?", (existing["id"],)).fetchone())
                    rescheduled = True
                else:
                    rescheduled = False
                    new_row = self._insert(conn, req, p, score, why, b, unit, skill, ts)
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        if rescheduled:
            return await self._finish_reschedule(existing, new_row, p, why)
        # Side effects after the reservation is safe in the DB (no lock held while notifying people).
        await self._after_booking(new_row, p, why)
        out = self._result(new_row, p.resource)
        if p.moves:
            out["priority_decision"] = (f"Took the slot of {len(p.moves)} lower-priority job(s) ({p.moves[0][0]['priority_label']}); "
                                        "they were moved and that guest has been told. Do not mention other guests.")
        if p.free_start and p.free_start != p.start:
            out["without_priority_it_would_have_been"] = label(p.free_start)
        return out

    def _insert(self, conn, req: Request, p: Plan, score: int, why: str, b: dict, unit: dict, skill: str, ts: str) -> dict[str, Any]:
        cur = conn.execute(
            "INSERT INTO staff_bookings (resource_id, job, title, skill, details, booking_code, guest_name, flat_name, city, "
            "ticket_id, start_at, end_at, duration_min, priority_score, priority_label, case_priority, paid, price_eur, "
            "quantity, status, bump_count, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'booked', 0, ?, ?)",
            (p.resource.id, req.job, JOBS[req.job]["title"], skill, req.details[:300], req.booking_code,
             (b.get("guest") or {}).get("fullName", ""), (unit.get("profile") or {}).get("name", ""),
             _city(req.booking_code), req.ticket_id, p.start.isoformat(), p.end.isoformat(),
             JOBS[req.job]["minutes"], score, why, req.case_priority or "P3_normal", int(req.paid), req.price_eur,
             req.quantity, ts, ts))
        new_id = cur.lastrowid
        for row, r2, t2, e2 in p.moves:
            conn.execute(
                "UPDATE staff_bookings SET resource_id = ?, start_at = ?, end_at = ?, bumped_from = ?, bumped_by = ?, "
                "bump_reason = ?, bump_count = bump_count + 1, updated_at = ? WHERE id = ?",
                (r2.id, t2.isoformat(), e2.isoformat(), f"{label(_dt(row['start_at']))} ({self._res(row['resource_id']).name})",
                 new_id, why, ts, row["id"]))
        conn.commit()
        return dict(conn.execute("SELECT * FROM staff_bookings WHERE id = ?", (new_id,)).fetchone())

    async def _finish_reschedule(self, old: dict[str, Any], row: dict[str, Any], p: Plan, why: str) -> dict[str, Any]:
        t = self.tickets
        old_slot = label(_dt(old["start_at"]))
        if row["ticket_id"]:
            if row.get("task_event_id"):
                await t.reschedule_task(row["ticket_id"], int(row["task_event_id"]),
                                        task=self._task_text(row) + f" (moved from {old_slot} at the guest's request)",
                                        due=label(p.start))
            await t.add_event(row["ticket_id"], actor="Arbio staff schedule", event_type="schedule",
                              message=f"Rescheduled at the guest's request: {row['title']} {old_slot} -> "
                                      f"{label(p.start)}-{p.end.strftime('%H:%M')} ({p.resource.name})",
                              metadata={"staff_booking_id": row["id"], "from": old["start_at"], "to": row["start_at"]})
        for o, r2, t2, e2 in p.moves:
            await self._notify_bumped(o, r2, t2, e2, row, why)
        self.last_decision = {"at": label(self._now()), "booking_id": row["id"], "flat": row["flat_name"], "job": row["title"],
                              "who": p.resource.name, "slot": label(p.start), "priority": why + " · rescheduled",
                              "bumped": [{"booking_id": m[0]["id"], "flat": m[0]["flat_name"], "job": m[0]["title"],
                                          "priority": m[0]["priority_label"], "from": label(_dt(m[0]["start_at"])),
                                          "to": label(m[2]), "who": m[1].name} for m in p.moves]}
        await self.publish()
        return {**self._result(row, p.resource), "rescheduled_from": old_slot,
                "note": f"Moved from {old_slot} to this time; the guest has one booking for it, not two."}

    def _res(self, rid: str) -> Resource:
        return next((r for r in _all_resources() if r.id == rid), Resource(rid, rid, "?", "", "", frozenset(), (), ""))

    def _result(self, row: dict[str, Any], res: Resource) -> dict[str, Any]:
        return {"ok": True, "booked": row["title"], "booking_id": row["id"], "slot": label(_dt(row["start_at"])),
                "slot_iso": row["start_at"], "until": _dt(row["end_at"]).strftime("%H:%M"),
                "who": f"{res.name} ({res.partner})", "resource_kind": res.kind, "priority": row["priority_label"],
                "case": row["ticket_id"]}

    # ---------- after a booking: tasks, case events, the bumped guests ----------

    @staticmethod
    def _team(row: dict[str, Any]) -> str:
        return "cleaning_partner" if JOBS[row["job"]]["pool"] == "cleaning" else "property_management"

    def _task_text(self, row: dict[str, Any]) -> str:
        res = self._res(row["resource_id"])
        qty = f" x{row['quantity']}" if (row.get("quantity") or 1) > 1 else ""
        return (f"{row['title']}{qty} at {row['flat_name']}: {res.name} ({res.partner}), {label(_dt(row['start_at']))}-"
                f"{_dt(row['end_at']).strftime('%H:%M')}. Priority: {row['priority_label']}"
                + (f". {row['details'][:120]}" if row.get("details") else ""))

    async def _after_booking(self, row: dict[str, Any], p: Plan, why: str) -> None:
        t = self.tickets
        if row["ticket_id"]:
            # One task per job: if Mia already wrote the partner a task for this job, the booking takes it over.
            _, task_id, _ = await t.upsert_task(row["ticket_id"], team=self._team(row), task=self._task_text(row),
                                                due=label(p.start), actor="Arbio staff schedule", staff_booking_id=row["id"])
            conn = self._conn()
            try:
                conn.execute("UPDATE staff_bookings SET task_event_id = ? WHERE id = ?", (task_id, row["id"]))
                conn.commit()
            finally:
                conn.close()
            msg = f"Staff booked: {p.resource.name} ({p.resource.partner}) {label(p.start)}-{p.end.strftime('%H:%M')} · priority {why}"
            if p.moves:
                msg += " · PRIORITY DECISION: took the slot of " + "; ".join(
                    f"{m[0]['ticket_id'] or 'booking #' + str(m[0]['id'])} ({m[0]['priority_label']}), moved to {label(m[2])}"
                    for m in p.moves)
            await t.add_event(row["ticket_id"], actor="Arbio staff schedule", event_type="schedule", message=msg,
                              metadata={"staff_booking_id": row["id"], "resource": p.resource.name, "start": row["start_at"]})
        for old, r2, t2, e2 in p.moves:
            await self._notify_bumped(old, r2, t2, e2, row, why)
        self.last_decision = {
            "at": label(self._now()), "booking_id": row["id"], "flat": row["flat_name"], "job": row["title"],
            "who": p.resource.name, "slot": label(p.start), "priority": why,
            "bumped": [{"booking_id": m[0]["id"], "flat": m[0]["flat_name"], "job": m[0]["title"], "priority": m[0]["priority_label"],
                        "from": label(_dt(m[0]["start_at"])), "to": label(m[2]), "who": m[1].name} for m in p.moves],
        }
        await self.publish()

    async def _notify_bumped(self, old: dict[str, Any], r2: Resource, t2: datetime, e2: datetime,
                             by: dict[str, Any], why: str) -> None:
        t = self.tickets
        old_start = _dt(old["start_at"])
        shift = t2 - old_start
        big = bool(old["paid"]) and shift > GOODWILL_SHIFT
        new_slot = f"{label(t2)}-{e2.strftime('%H:%M')}"
        if old["ticket_id"]:
            await t.add_event(old["ticket_id"], actor="Arbio staff schedule", event_type="schedule_bumped",
                              message=(f"{old['title']} moved from {label(old_start)} to {new_slot} ({r2.name}): the person "
                                       f"was needed for a higher-priority job ({why}) on {by['ticket_id'] or 'another case'}."),
                              metadata={"staff_booking_id": old["id"], "bumped_by": by["id"], "from": old["start_at"],
                                        "to": t2.isoformat()})
            if old.get("task_event_id"):
                moved = {**old, "resource_id": r2.id, "start_at": t2.isoformat(), "end_at": e2.isoformat()}
                await t.reschedule_task(old["ticket_id"], int(old["task_event_id"]), task=self._task_text(moved) +
                                        f" (moved from {label(old_start)})", due=label(t2))
            if big:
                await t.add_task(old["ticket_id"], team="guest_experience",
                                 task=(f"Goodwill for {old['guest_name']}: paid {old['title']} (EUR {old['price_eur']}) was moved by "
                                       f"{shift.total_seconds() / 3600:.1f} h, from {label(old_start)} to {label(t2)}, for an "
                                       "urgent job of another guest. Offer a goodwill gesture."),
                                 due="within 2 h", actor="Arbio staff schedule")
        await t.event_hub.publish("schedule.bumped", {
            "booking_id": old["id"], "booking_code": old["booking_code"], "guest": old["guest_name"], "job": old["title"],
            "from": label(old_start), "to": f"{label(t2)}-{e2.strftime('%H:%M')}", "who": r2.name,
            "by_booking_id": by["id"], "by_booking_code": by["booking_code"], "by_priority": why,
            "by_score": by["priority_score"], "bumped_score": old["priority_score"],
            "bumped_priority": old["priority_label"], "goodwill_task": big})
        first = (old["guest_name"] or "there").split()[0]
        text = (f"Hi {first}, a change to your {old['title'].lower()}: it is now {new_slot} instead of {label(old_start)}, "
                "because our team had to take an urgent job for another guest first.")
        if big:
            text += (" That is a big change, so our Guest Experience team will get back to you within 2 hours with a "
                     "goodwill gesture.")
        else:
            text += " Sorry for the change; nothing else changes for you."
        await t.add_message(old["booking_code"], direction="out", sender="Mia (Arbio)", text=text,
                            sim_at=self._now().isoformat())
        from app.live_agent import LIVE_CALLS
        call = LIVE_CALLS.get(old["booking_code"])
        if call:
            try:
                await call.backoffice_update(text + (" (Their payment is unchanged; the goodwill task exists.)" if big else ""))
            except Exception:
                pass

    # ---------- visibility ----------

    def snapshot(self, hours: int = 48) -> dict[str, Any]:
        now = self._now()
        conn = self._conn()
        try:
            busy = self._busy(conn, now)
        finally:
            conn.close()
        lo, hi = now - timedelta(hours=2), now + timedelta(hours=hours)
        out = []
        for r in resources():
            items = []
            for b in sorted(busy.get(r.id, []), key=lambda b: b.start):
                if not (lo <= b.start <= hi):
                    continue
                if b.plan:
                    items.append({"source": "plan", "start": b.start.isoformat(), "slot": label(b.start),
                                  "until": (b.end - TRAVEL_BUFFER).strftime("%H:%M"), "job": b.plan["job"],
                                  "flat": b.plan["flat"], "priority": "planned (fixed)"})
                else:
                    row = b.row
                    items.append({"source": "mia", "id": row["id"], "booking_code": row["booking_code"], "job_kind": row["job"],
                                  "status": row["status"], "end": row["end_at"], "start": row["start_at"], "slot": label(b.start),
                                  "until": _dt(row["end_at"]).strftime("%H:%M"), "job": row["title"], "flat": row["flat_name"],
                                  "guest": row["guest_name"], "priority": row["priority_label"], "score": row["priority_score"],
                                  "case_id": row["ticket_id"], "paid": bool(row["paid"]), "bumped_from": row["bumped_from"],
                                  "bump_reason": row["bump_reason"]})
            out.append({"id": r.id, "name": r.name, "kind": r.kind, "partner": r.partner, "city": r.city,
                        "availability": r.availability, "skills": sorted(r.skills), "bookings": items})
        pools: dict[str, int] = {}
        for r in resources():
            k = f"{r.kind}:{r.city}"
            pools[k] = pools.get(k, 0) + 1
        return {"now": label(now), "capacity_override": capacity_override(), "resources": out, "pool_sizes": pools,
                "last_decision": self.last_decision,
                "rules": {"travel_buffer_min": int(TRAVEL_BUFFER.total_seconds() // 60), "bump_margin": BUMP_MARGIN,
                          "bump_freeze_min": int(BUMP_FREEZE.total_seconds() // 60),
                          "durations_min": {k: v["minutes"] for k, v in JOBS.items()}}}

    async def publish(self) -> None:
        try:
            snap = self.snapshot()
        except Exception:
            return
        await self.tickets.event_hub.publish("schedule.updated", snap)

    async def release(self, booking_codes: list[str]) -> int:
        """Test/demo helper (staff only): free every future booking of these guests, as if they had never booked."""
        async with self._lock:
            conn = self._conn()
            try:
                n = 0
                for code in booking_codes[:50]:
                    n += conn.execute("UPDATE staff_bookings SET status = 'released', updated_at = ? WHERE status = 'booked' "
                                      "AND booking_code = ?", (utc_now_iso(), code)).rowcount
                conn.commit()
            finally:
                conn.close()
        await self.publish()
        return n

    def clear(self, conn) -> None:
        conn.execute("DELETE FROM staff_bookings")
        self.last_decision = None
