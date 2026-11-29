"""Cases, tasks and messages on SQLite, caller verification, simulated flat actions, and the in-process event hub.

- TicketSystem: one case per guest problem (ensure_case is serialised), its timeline in ticket_events, team tasks
  (upsert_task: same team and topic updates the open task), the guest's message thread, booking lookup and the
  verification of unknown callers, and the guest-safe view of a case (guest_case / guest_timeline).
- OpsEventHub: bounded pub/sub for the dashboard, /tech, the guest feed and the ClickHouse sink; a slow subscriber
  is dropped instead of slowing down the publishers.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from datetime import datetime, timezone
import unicodedata
import weakref
from pathlib import Path
from typing import Any

from app.database import get_connection, init_db, utc_now_iso
from app.playbooks import get_playbook
from app.process import sla
from app.process.records import Records
from app.sim_clock import clock


def _norm_name(name: str) -> str:
    """'Zieliński, Anna' and 'anna zielinski' compare equal."""
    plain = unicodedata.normalize("NFKD", (name or "").casefold().translate(str.maketrans("łøđ", "lod")))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(sorted(re.findall(r"\w+", plain)))


def _digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


MAX_LIST = 500   # most rows any list query returns (board, decision log, message thread)


def _clamp(limit: Any, most: int) -> int:
    return max(1, min(int(limit), most))


def _norm_id(code: str) -> str:
    """Reservation ids as people say them: without 'rsv', dashes or spaces."""
    return re.sub(r"[^a-z0-9]", "", (code or "").casefold()).removeprefix("rsv")


class OpsEventHub:
    """In-process pub/sub hub broadcasting live ticket, decision, and call updates to ops clients.

    Every subscriber queue is bounded. A subscriber that falls behind is dropped (its socket notices via active()),
    except a lasting one (the ClickHouse sink): it loses its oldest events instead, so a burst (a fast replay, a slow
    database) never disconnects it for good."""

    def __init__(self, max_subscribers: int = 64) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._lasting: set[asyncio.Queue[dict[str, Any]]] = set()
        self.max_subscribers = max_subscribers

    def subscribe(self, maxsize: int = 200, *, lasting: bool = False) -> asyncio.Queue[dict[str, Any]]:
        if len(self._subscribers) >= self.max_subscribers:
            raise RuntimeError("too many event subscribers")
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        if lasting:
            self._lasting.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)
        self._lasting.discard(queue)

    def active(self, queue: asyncio.Queue[dict[str, Any]]) -> bool:
        return queue in self._subscribers

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        from app.security import redact_deep
        event = {
            "type": event_type,
            "timestamp": utc_now_iso(),
            "payload": redact_deep(payload),   # every subscriber (ops console, guest feed, ClickHouse): no door codes
        }
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                if q in self._lasting:
                    q.get_nowait()          # the oldest event goes, the subscriber stays
                    q.put_nowait(event)
                else:
                    stale.append(q)
        for q in stale:
            self._subscribers.discard(q)


TOPIC_RX = {
    "stay": r"extension|extend|verläng|late check|early check|spät\w* check|früh\w* check|move (the )?cleaning|"
            r"new cleaning time|cleaning time for|accept the extension|check-?out until|check-?in from",
    "cleaning": r"clean|putz|reinig|ménage|nettoy|limpi|sprząt|pulizi|housekeep|mould|schimmel|moisissure",
    "towels": r"towel|linen|handt|bettw|sheet|serviet|toall|ręczn|asciugam",
    "repair": r"repair|technic|plumb|leak|tap|drip|heating|heiz|boiler|radiator|electr|lamp|light|wifi|router|internet|"
              r"lock|door|window|oven|washing|dishwasher|fridge|shower|hot water|warmwasser|appliance|chair|pest|bug",
    "money": r"goodwill|refund|compens|credit|erstatt|gutschrift|hotel|reimburs|receipt",
    "move": r"relocat|alternative flat|another (flat|apartment)|hold (the )?flat|umzug",
    "callback": r"call (the guest )?back|ring back|update the guest|inform the guest|rückruf|follow[- ]?up|check in with the guest",
    "access": r"code|pin|key ?box|access|check-in instructions|self check",
}
SERVICE_TOPICS = {"cleaning", "towels", "repair"}


def task_topics(text: str) -> set[str]:
    t = (text or "").lower()
    found = {k for k, rx in TOPIC_RX.items() if re.search(rx, t)}
    if "stay" in found:
        return {"stay"}            # "move the cleaning for the extension" is the stay change, not a cleaning job
    if "towels" in found and "cleaning" in found and re.search(r"towel change|fresh towels", t):
        found.discard("cleaning")
    return found


TOPIC_ORDER = ["stay", "money", "move", "callback", "access", "towels", "cleaning", "repair"]


def primary_topic(topics: set[str]) -> str:
    return next((t for t in TOPIC_ORDER if t in topics), "")


def same_task(a: str, b: str) -> bool:
    """Same job for the same team? Topic overlap (cleaning, towels, repair, money, ...), else heavy word overlap."""
    ta, tb = task_topics(a), task_topics(b)
    if ta and tb:
        return primary_topic(ta) == primary_topic(tb)
    wa, wb = set(re.findall(r"\w{4,}", (a or "").lower())), set(re.findall(r"\w{4,}", (b or "").lower()))
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= 0.6


# Tasks a closed case still owes (HOW_WE_WORK rules 4-5 and template 6): money owed to the guest, its approval, and
# the backup key job, which stays open until the key is back.
KEEP_AFTER_CLOSE = re.compile(r"refund|compensation|goodwill|approve|erstatt|backup key|key is back|key back", re.I)
VALID_STATUSES = {"open", "in_progress", "waiting_team", "escalated_human", "resolved"}
VALID_PRIORITIES = sla.PRIORITIES


class TicketSystem:
    """SQLite-backed live ticket, booking, and operational action manager."""

    def __init__(self, db_path: Path, event_hub: OpsEventHub, ai_credit_limit_eur: int = 75) -> None:
        self.db_path = db_path
        self.event_hub = event_hub
        self.ai_credit_limit_eur = ai_credit_limit_eur
        self._locks: dict[str, weakref.WeakValueDictionary[str, asyncio.Lock]] = {}
        init_db(db_path)
        from app.security import register_codes
        with self._conn() as conn:
            register_codes(r["smart_lock_pin"] for r in conn.execute("SELECT smart_lock_pin FROM bookings"))
        from app.scheduler import StaffScheduler
        self.schedule = StaffScheduler(self)   # every staff-consuming action goes through here
        self.records = Records(db_path)        # process state of HOW_WE_WORK.md (app/process)
        from app.process.emergency import Emergencies
        self.emergencies = Emergencies(self)   # danger and building emergencies with the guide's clocks

    @staticmethod
    def sla_for(priority: str, created_at: str | None = None) -> int:
        """SLA minutes counted from the case's creation (the board counts down from created_at), by the guide's speed
        for this priority from now on the simulated clock (rule 3). A priority change moves the due time."""
        minutes = sla.sla_minutes(priority, clock.now())
        if created_at:
            minutes += max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(created_at)).total_seconds() // 60))
        return minutes

    def _conn(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

    def _lock(self, kind: str, key: str) -> asyncio.Lock:
        """One asyncio lock per (kind, key). Held weakly: it goes away once nobody holds or waits for it, so the
        number of locks stays bounded however many bookings and cases pass through."""
        locks = self._locks.setdefault(kind, weakref.WeakValueDictionary())
        lock = locks.get(key)
        if lock is None:
            lock = locks[key] = asyncio.Lock()
        return lock

    # ---------- Bookings ----------

    def list_bookings(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM bookings ORDER BY booking_code").fetchall()
            return [dict(r) for r in rows]

    def lookup_booking(self, booking_code: str) -> dict[str, Any] | None:
        """Exact booking code only (internal use, signed links, staff). Never a fuzzy search: see verify_caller."""
        q = (booking_code or "").strip()
        if not q or len(q) > 64:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM bookings WHERE lower(booking_code) = lower(?)", (q,)).fetchone()
            if not row:
                return None
            booking = dict(row)
            tickets = conn.execute(
                "SELECT * FROM tickets WHERE booking_code = ? ORDER BY updated_at DESC",
                (booking["booking_code"],),
            ).fetchall()
            booking["open_tickets"] = [dict(t) for t in tickets]
            return booking

    def verify_caller(self, *, full_name: str = "", reservation_id: str = "", phone: str = "", email: str = "") -> dict[str, Any] | None:
        """Identify an unknown caller: the full name on the booking AND one more matching fact on file (reservation id,
        the last 9 digits of the phone, or the email). Names and flats can be guessed, so neither alone identifies
        anyone, and a flat name is never a second fact. Several matches must all be the same person."""
        name = _norm_name(full_name)
        if len(name.split()) < 2:
            return None
        rid, mail, digits = _norm_id(reservation_id), (email or "").strip().casefold(), _digits(phone)
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM bookings WHERE booking_code != 'UNVERIFIED-CALLER'")]
        matches = []
        for b in rows:
            if _norm_name(b["guest_name"]) != name:
                continue
            own_digits = _digits(b["guest_phone"])
            if ((len(rid) >= 8 and rid == _norm_id(b["booking_code"]))
                    or (len(digits) >= 9 and len(own_digits) >= 9 and digits[-9:] == own_digits[-9:])
                    or (len(mail) >= 5 and mail == (b["guest_email"] or "").strip().casefold())):
                matches.append(b)
        if not matches:
            return None
        if len(matches) > 1:
            # Several stays of the SAME person (same email and phone): take the current one, else the next, else
            # the latest. Different people sharing a name and a fact stay unverified.
            if len({((b["guest_email"] or "").lower(), _digits(b["guest_phone"])) for b in matches}) != 1:
                return None
            from app import arbio_data
            ph = {b["booking_code"]: arbio_data.stay_phase(b["booking_code"]) for b in matches}
            matches = ([b for b in matches if ph[b["booking_code"]] == "in_house"]
                       + sorted((b for b in matches if ph[b["booking_code"]] == "upcoming"), key=lambda b: b["check_in"])
                       + sorted((b for b in matches if ph[b["booking_code"]] not in ("in_house", "upcoming")),
                                key=lambda b: b["check_in"], reverse=True))
        return self.lookup_booking(matches[0]["booking_code"])

    # ---------- Tickets ----------

    def list_tickets(self, status: str | None = None, limit: int = MAX_LIST) -> list[dict[str, Any]]:
        """The board: newest first (people's cases on top), at most `limit` cases with their last 12 steps each."""
        limit = _clamp(limit, MAX_LIST)
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tickets WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tickets ORDER BY escalated_to_human DESC, updated_at DESC LIMIT ?", (limit,)
                ).fetchall()
            tickets = [dict(r) for r in rows]
            for t in tickets:
                events = conn.execute(
                    "SELECT * FROM ticket_events WHERE ticket_id = ? ORDER BY id DESC LIMIT 12",
                    (t["id"],),
                ).fetchall()
                t["events"] = [
                    {
                        **dict(e),
                        "metadata": json.loads(e["metadata_json"] or "{}"),
                    }
                    for e in events
                ]
            return tickets

    def get_ticket(self, ticket_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if not row:
                return None
            t = dict(row)
            events = conn.execute(
                "SELECT * FROM ticket_events WHERE ticket_id = ? ORDER BY id ASC",
                (ticket_id,),
            ).fetchall()
            t["events"] = [
                {**dict(e), "metadata": json.loads(e["metadata_json"] or "{}")}
                for e in events
            ]
            return t

    def owned_ticket(self, ticket_id: str | None, booking_code: str) -> str | None:
        """ticket_id if that case belongs to this booking, else None. Every write that names a case goes through
        here, so one guest's conversation can never add to, escalate or credit another guest's case."""
        if not ticket_id:
            return None
        with self._conn() as conn:
            row = conn.execute("SELECT id FROM tickets WHERE id = ? AND lower(booking_code) = lower(?)",
                               (ticket_id, booking_code or "")).fetchone()
        return row["id"] if row else None

    @staticmethod
    def _next_ticket_id(conn: sqlite3.Connection) -> str:
        """The next case number. Call inside a write transaction (BEGIN IMMEDIATE): then no other process (a second
        worker on the same database) can read the same highest number before this insert commits."""
        row = conn.execute("SELECT MAX(CAST(substr(id, 5) AS INTEGER)) FROM tickets WHERE id LIKE 'TKT-%'").fetchone()
        return f"TKT-{max(row[0] or 0, 1049) + 1}"

    async def create_or_update_ticket(
        self,
        *,
        booking_code: str,
        title: str,
        description: str,
        resolution_path: str = "general_inquiry",
        priority: str | None = None,
        status: str | None = None,
        ticket_id: str | None = None,
        assigned_agent: str | None = "Arbio AI Voice Agent",
        actor: str = "Arbio AI Voice Agent",
    ) -> dict[str, Any]:
        playbook = get_playbook(resolution_path)
        booking = self.lookup_booking(booking_code)
        if not booking:
            # Never attach a case to somebody else's booking: an unidentified caller gets the placeholder row.
            booking = self.lookup_booking("UNVERIFIED-CALLER")
            if not booking:
                raise ValueError("unknown booking")
            booking_code = booking["booking_code"]
        if priority not in VALID_PRIORITIES:
            priority = None
        if status not in VALID_STATUSES:
            status = None   # an update keeps the case's status (a resolved case is never re-opened by a note)
        title, description = (title or "Guest case")[:200], (description or "")[:4000]

        eff_priority = priority or playbook.default_priority
        now = utc_now_iso()

        ticket_id = self.owned_ticket(ticket_id, booking["booking_code"])   # another booking's case: a new one
        with self._conn() as conn:
            existing = None
            if ticket_id:
                existing = conn.execute(
                    "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
                ).fetchone()

            if existing:
                status = status or existing["status"]
                # Updates add to the case: keep a specific title, append the new description.
                if not str(existing["title"]).startswith(("Guest case", "Guest request")):
                    title = existing["title"]
                if description and description not in (existing["description"] or ""):
                    description = ((existing["description"] or "") + "\n" + description).strip()[-4000:]
                else:
                    description = existing["description"]
                conn.execute(
                    """
                    UPDATE tickets
                    SET category = ?, resolution_path = ?, priority = ?, status = ?,
                        assigned_team = ?, assigned_agent = COALESCE(?, assigned_agent),
                        title = ?, description = ?, sla_minutes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        playbook.id,
                        playbook.id,
                        eff_priority,
                        status,
                        playbook.team,
                        assigned_agent,
                        title,
                        description,
                        self.sla_for(eff_priority, existing["created_at"]) if eff_priority != existing["priority"]
                        else existing["sla_minutes"],
                        now,
                        ticket_id,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        actor,
                        "ticket_updated",
                        f"Updated status={status}, priority={eff_priority}, path={playbook.id}: {description[:180]}",
                        json.dumps({"status": status, "priority": eff_priority, "path": playbook.id}),
                        now,
                    ),
                )
                final_id = ticket_id
                event_name = "ticket.updated"
            else:
                status = status or "open"
                conn.execute("BEGIN IMMEDIATE")   # number and insert in one write transaction (several workers)
                final_id = self._next_ticket_id(conn)
                conn.execute(
                    """
                    INSERT INTO tickets (
                        id, booking_code, guest_name, flat_name, category, resolution_path,
                        priority, status, assigned_team, assigned_agent, title, description,
                        credit_applied_eur, escalated_to_human, escalation_reason, handoff_summary,
                        sla_minutes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, NULL, NULL, ?, ?, ?)
                    """,
                    (
                        final_id,
                        booking["booking_code"],
                        booking["guest_name"],
                        booking["flat_name"],
                        playbook.id,
                        playbook.id,
                        eff_priority,
                        status,
                        playbook.team,
                        assigned_agent,
                        title,
                        description,
                        self.sla_for(eff_priority),
                        now,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        final_id,
                        actor,
                        "ticket_created",
                        f"Opened {eff_priority} ticket on path '{playbook.title}' ({playbook.team}).",
                        json.dumps({"priority": eff_priority, "path": playbook.id, "team": playbook.team}),
                        now,
                    ),
                )
                event_name = "ticket.created"
            conn.commit()

        ticket = self.get_ticket(final_id)
        if ticket is None:
            raise RuntimeError(f"ticket {final_id} was written but cannot be read back")
        await self.event_hub.publish(event_name, ticket)
        return ticket

    async def update_ticket_status(
        self,
        ticket_id: str,
        *,
        status: str,
        actor: str = "Human Support Agent",
        note: str | None = None,
        assigned_agent: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in VALID_STATUSES:
            raise ValueError(f"status must be one of {sorted(VALID_STATUSES)}")
        note = (note or "")[:1000] or None
        assigned_agent = (assigned_agent or "")[:120] or None
        current = self.get_ticket(ticket_id)
        if not current:
            return None
        if status == "resolved" and current["status"] != "resolved":
            await self._close_open_work(current, actor, note or "case closed")
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE tickets
                SET status = ?, assigned_agent = COALESCE(?, assigned_agent), updated_at = ?
                WHERE id = ?
                """,
                (status, assigned_agent, now, ticket_id),
            )
            conn.execute(
                """
                INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    ticket_id,
                    actor,
                    "status_changed",
                    note or f"Ticket marked as {status}.",
                    json.dumps({"status": status, "assigned_agent": assigned_agent}),
                    now,
                ),
            )
            conn.commit()
        ticket = self.get_ticket(ticket_id)
        if ticket:
            await self.event_hub.publish("ticket.updated", ticket)
        return ticket

    async def _close_open_work(self, ticket: dict[str, Any], actor: str, why: str) -> None:
        """A closed case owes nothing any more: its staff bookings are cancelled (the person is free again) and its open
        tasks are marked done, so neither the schedule, the chaser nor the next call treats it as pending."""
        with self._conn() as conn:
            booked = [r["id"] for r in conn.execute(
                "SELECT id FROM staff_bookings WHERE ticket_id = ? AND status = 'booked'", (ticket["id"],))]
        for booking_id in booked:
            await self.schedule.cancel(ticket["booking_code"], booking_id=booking_id, reason=f"case closed: {why}"[:200],
                                       actor=actor)
        for e in (self.get_ticket(ticket["id"]) or {}).get("events", []):
            m = e["metadata"] or {}
            if e["event_type"] == "task" and not m.get("done") and not KEEP_AFTER_CLOSE.search(m.get("task", "")):
                await self.set_task_done(ticket["id"], e["id"], f"not needed: case closed ({why[:120]})", actor=actor)

    # ---------- Operational Flat Actions ----------

    async def execute_flat_action(
        self,
        *,
        booking_code: str,
        action: str,
        ticket_id: str | None = None,
        amount_eur: int | None = None,
        details: str = "",
        case_priority: str | None = None,   # Decision 1's priority for the staff schedule (else the case's)
        tried: str = "",                    # template 7: the remote fix tried first (logged on the case)
        guest_agrees_visit: bool | None = None,   # template 7: visits announced; False = nobody enters
    ) -> dict[str, Any]:
        booking = self.lookup_booking(booking_code)
        if not booking or booking["booking_code"] == "UNVERIFIED-CALLER":
            return {"ok": False, "error": "Booking not found or caller not verified."}
        booking_code = booking["booking_code"]
        ticket_id = self.owned_ticket(ticket_id, booking_code)
        details = (details or "")[:500]

        # Enforced here, for every path (live call, case worker, scheduler): nothing is done to a flat for a guest
        # who is not staying there. Goodwill (money) is fine for past guests.
        if booking_code.startswith("rsv-") and action != "apply_goodwill_credit":
            from app import arbio_data
            from app.sim_clock import clock
            phase = arbio_data.stay_phase(booking_code, clock.now().date().isoformat())
            if phase != "in_house":
                return {"ok": False, "not_in_house": True, "error": (
                    f"The guest is not staying in the flat now (stay {booking['check_in']} to {booking['check_out']}): "
                    "nothing can be sent to or changed in the flat.")}
        if action in ("reset_smart_lock_pin", "remote_unlock_door"):
            from app.security import FLAT_ACCESS
            if not FLAT_ACCESS.hit(f"{booking_code}:access"):
                return {"ok": False, "error": (
                    "Too many code resets / remote unlocks for this booking in the last hour. A colleague must check it.")}

        now = utc_now_iso()
        result: dict[str, Any]

        if action in ("reset_smart_lock_pin", "remote_unlock_door") and booking["smart_lock_id"] == "none":
            return {
                "ok": False,
                "error": (
                    f"{booking['flat_name']} has no smart lock ({booking['smart_lock_model']}). "
                    "Walk the guest through the key box steps, or open a ticket for Property Management."
                ),
            }

        if action == "reset_smart_lock_pin":
            if "offline" in booking["smart_lock_status"].lower():
                return {
                    "ok": False,
                    "needs_field_ops": True,
                    "error": (
                        f"Smart lock {booking['smart_lock_id']} is currently reporting "
                        f"'{booking['smart_lock_status']}' and cannot sync a new PIN remotely: someone must open on site."
                    ),
                }
            import secrets as _secrets
            from app.security import register_codes
            new_pin = f"{_secrets.randbelow(900000) + 100000}"
            register_codes([new_pin])
            with self._conn() as conn:
                conn.execute(
                    "UPDATE bookings SET smart_lock_pin = ? WHERE booking_code = ?",
                    (new_pin, booking["booking_code"]),
                )
                conn.commit()
            result = {
                "ok": True,
                "action": action,
                "flat_name": booking["flat_name"],
                "lock_id": booking["smart_lock_id"],
                "message": (f"New personal code issued for {booking['flat_name']} and sent to the guest by SMS; it is also on the "
                            "reservation page. Active immediately. Do not say the code on the phone."),
            }

        elif action == "remote_unlock_door":
            if "offline" in booking["smart_lock_status"].lower():
                return {
                    "ok": False,
                    "needs_field_ops": True,
                    "error": (
                        f"Remote unlock failed: {booking['smart_lock_id']} reports '{booking['smart_lock_status']}': "
                        "someone must open on site."
                    ),
                }
            result = {
                "ok": True,
                "action": action,
                "flat_name": booking["flat_name"],
                "lock_id": booking["smart_lock_id"],
                "message": f"Remote unlock pulse sent to {booking['smart_lock_model']} ({booking['smart_lock_id']}). Door latch open for 15 seconds.",
            }

        elif action in ("dispatch_housekeeping", "dispatch_maintenance") and booking_code.startswith("rsv-"):
            result = await self._dispatch(booking, action, ticket_id, details, case_priority, tried, guest_agrees_visit)
            if not result.get("ok"):
                return result

        elif action in ("use_backup_key", "no_way_in", "request_item"):
            result = await self._process_action(booking, action, ticket_id, details)
            if not result.get("ok") and not result.get("needs_field_ops"):
                return result

        elif action == "dispatch_housekeeping":
            result = {
                "ok": True,
                "action": action,
                "partner": booking["cleaning_partner"],
                "status": "requested",
                "message": (f"Cleaning request sent to {booking['cleaning_partner']} for {booking['flat_name']}: "
                            f"{details or 'refresh, linen and towels'}. The partner confirms the time; Guest Communication "
                            "tells the guest. Do not promise an exact time before it is confirmed."),
            }

        elif action == "dispatch_maintenance":
            pm = "property_management_at" if booking["city"] == "Wien" else "property_management_de"
            result = {
                "ok": True,
                "action": action,
                "team": pm,
                "status": "requested",
                "message": (f"Repair job created and sent to {pm} for {booking['flat_name']}: {details or 'inspection'}. "
                            "Property Management books the technician and confirms a time (weekends: emergency on-call only, "
                            "technicians may charge a weekend surcharge). Do not promise an arrival time before it is confirmed."),
            }

        elif action == "send_noise_alert":
            result = {
                "ok": True,
                "action": action,
                "flat_name": booking["flat_name"],
                "message": f"Sent quiet-hours alert to building concierge and adjacent Arbio units at {booking['flat_address']}.",
            }

        elif action == "apply_goodwill_credit":
            try:
                requested = int(amount_eur or 0)
            except (TypeError, ValueError):
                requested = 0
            if requested <= 0:
                return {"ok": False, "error": "Specify a positive amount_eur for goodwill credit."}
            # The cap is cumulative per booking (all its cases), checked and booked under one per-booking lock.
            async with self._lock("credit", booking_code):
                if not ticket_id:
                    ticket_id = await self.ensure_case(
                        booking_code, title=f"Goodwill · {booking['flat_name']}", description="Goodwill credit.",
                        resolution_path="billing_refund_relocation", status="in_progress")
                already = self.credit_total(booking_code)
                left = max(0, self.ai_credit_limit_eur - already)
                if requested > left:
                    return {
                        "ok": False,
                        "requires_team_approval": "guest_experience",
                        "already_applied_eur": already,
                        "error": (
                            f"EUR {requested} is above what you may still give: EUR {left} of the EUR {self.ai_credit_limit_eur} "
                            f"cap per booking (EUR {already} already applied). Do not promise it. Create an assign_team_task "
                            "for guest_experience with the request and tell the guest when they will hear back."
                        ),
                    }
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE tickets SET credit_applied_eur = credit_applied_eur + ?, updated_at = ? WHERE id = ?",
                        (requested, now, ticket_id),
                    )
                    conn.commit()
            result = {
                "ok": True,
                "action": action,
                "credit_eur": requested,
                "total_for_booking_eur": already + requested,
                "message": f"Applied EUR {requested} goodwill credit to booking {booking['booking_code']} (refund to original payment method within 3-5 business days).",
            }
        else:
            return {"ok": False, "error": f"Unknown action '{action}'."}

        if ticket_id:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        "Arbio Ops Automation",
                        f"action:{action}",
                        result["message"],
                        json.dumps(result),
                        now,
                    ),
                )
                conn.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (now, ticket_id))
                conn.commit()
            updated = self.get_ticket(ticket_id)
            if updated:
                await self.event_hub.publish("ticket.updated", updated)

        await self.event_hub.publish("ops.action_executed", {**result, "booking_code": booking["booking_code"], "ticket_id": ticket_id})
        return result

    async def _dispatch(self, booking: dict[str, Any], action: str, ticket_id: str | None, details: str,
                        case_priority: str | None, tried: str, guest_agrees: bool | None) -> dict[str, Any]:
        """A free fix of Arbio's fault, booked on the shared staff schedule with a concrete person and slot. Repairs
        follow template 7 (visit consent, due date, the building's systems) and template 8 (wifi urgency)."""
        from app.process import cleaning, emergency, repairs
        from app.scheduler import Request, detect_skill
        code, d = booking["booking_code"], (details or "").lower()
        cleaning_words = re.search(r"clean|dirty|schmutz|putz|stain|smell|towel|linen|handt|bettw|sheet|mould|mold|schimmel|"
                                   r"dust|hair|trash|müll|nettoy|ménage|limpi|sprząt", d)
        if action == "dispatch_maintenance" or (detect_skill(d) != "general" and not cleaning_words):
            job = "repair"   # a battery, a lock or a radiator is a technician's job, whatever the model picked
        elif re.search(r"towel|linen|handt|bettw|sheet", d) and not re.search(r"clean|dirty|schmutz|putz|stain|smell", d):
            job = "linen_drop"
        else:
            job = "housekeeping"
        case = self.get_ticket(ticket_id) if ticket_id else None
        priority = sla.normalise(case_priority or (case or {}).get("priority"), "P2_high")
        if job == "repair":
            if self.emergencies.open_for(code) and emergency.touches_building_system(details):
                return {"ok": False, "building_system": True, "error": (
                    "This is the building's system during a building emergency: the building management fixes it; nobody "
                    "from Arbio or the cleaning partner touches heating, hot water, the lift or the wiring.")}
            priority = repairs.wifi_priority(code, details, priority)
            when = repairs.visit(priority, guest_agrees)
            if when != "now":
                await repairs.record_job(self, booking, ticket_id, priority=priority, details=details, tried=tried,
                                         when=when, slot=None, actor="Arbio Ops Automation")
                return {"ok": True, "action": action, "status": when, "case": ticket_id, "message": (
                    "The guest said no to a visit: nobody enters. Property Management plans the repair after the guest "
                    "leaves." if when == "refused" else
                    "Not urgent: the repair job is planned for after the guest leaves. If the guest wants it fixed during "
                    "the stay, ask them and book again with guest_agrees_visit=true.")}
        sched = await self.schedule.book(Request(booking_code=code, job=job, ticket_id=ticket_id, paid=False,
                                                 case_priority=priority, details=details or ""))
        if job == "repair":
            await repairs.record_job(self, booking, ticket_id, priority=priority, details=details, tried=tried, when="now",
                                     slot=sched.get("slot"), actor="Arbio Ops Automation")
        elif job == "housekeeping" and ticket_id and cleaning.arrived_today(code):
            await cleaning.ask_partner(self, booking, ticket_id, "Arbio Ops Automation")   # template 9: the partner decides
        if not sched.get("ok"):
            team = "cleaning partner" if job != "repair" else "Property Management"
            return {"ok": True, "action": action, "status": "requested", "schedule": sched,
                    "message": (f"No free person on the staff schedule for {booking['flat_name']} before check-out. "
                                f"Request sent to the {team}; they confirm a time. Do not promise an exact time.")}
        what = "Cleaning" if job != "repair" else "Repair visit"
        surcharge = (" Weekend emergency call-out: a surcharge applies (Arbio pays)."
                     if job == "repair" and datetime.fromisoformat(sched["slot_iso"]).weekday() >= 5
                     and sched.get("resource_kind") == "technician" else "")
        announce = " This announces the visit: if the guest does not want anyone to enter, cancel it." if job == "repair" else ""
        result = {"ok": True, "action": action, "status": "booked", "slot": sched["slot"], "until": sched["until"],
                  "who": sched["who"], "priority": sched["priority"], "case": ticket_id,
                  "message": (f"{what} booked for {booking['flat_name']} ({details or 'refresh, linen and towels'}): "
                              f"{sched['who']}, {sched['slot']}-{sched['until']}. Free for the guest (Arbio's fault). "
                              f"Tell the guest this exact time and who comes.{surcharge}{announce}")}
        for k in ("priority_decision", "without_priority_it_would_have_been"):
            if k in sched:
                result[k] = sched[k]
        return result

    async def _process_action(self, booking: dict[str, Any], action: str, ticket_id: str | None, details: str) -> dict[str, Any]:
        """Template 6 (backup key, no way in) and template 5 (an item from the building's storage)."""
        from app.process import access, items
        ticket_id = ticket_id or await self.ensure_case(booking["booking_code"], title=f"Guest request · {booking['flat_name']}",
                                                        description=details or action, resolution_path="general_inquiry",
                                                        status="in_progress")
        if action == "use_backup_key":
            res = await access.use_backup_key(self, booking, ticket_id, "Arbio Ops Automation")
        elif action == "no_way_in":
            res = await access.no_way_in(self, booking, ticket_id, details or "nothing worked", "Arbio Ops Automation")
        else:
            res = await items.request(self, booking, ticket_id, details, "Arbio Ops Automation")
        return {"action": action, "message": res.get("note") or res.get("error") or "", **res}

    def credit_total(self, booking_code: str) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COALESCE(SUM(credit_applied_eur), 0) FROM tickets WHERE booking_code = ?",
                               (booking_code,)).fetchone()
        return int(row[0] or 0)

    # ---------- Human Escalation ----------

    async def escalate_ticket_to_human(
        self,
        *,
        booking_code: str,
        ticket_id: str | None,
        reason: str,
        handoff_summary: str,
        target_queue: str = "guest_communication",
        priority: str = "P1_urgent",
        resolution_path: str = "billing_refund_relocation",
    ) -> dict[str, Any]:
        ticket_id = self.owned_ticket(ticket_id, booking_code)
        if not ticket_id:
            created = await self.create_or_update_ticket(
                booking_code=booking_code,
                title=f"Escalated: {reason[:64]}",
                description=handoff_summary,
                resolution_path=resolution_path,
                priority=priority,
                status="escalated_human",
                assigned_agent=None,
            )
            ticket_id = created["id"]

        from app.process.handover import OWNER_TEAM, duty_role, team_of
        from app.security import redact_codes
        handoff_summary = redact_codes(handoff_summary or "")[:6000]
        reason = (reason or "")[:300]
        now = utc_now_iso()
        # Rule 2: the conversation goes to a team's on-duty role, never to a named person, and Guest Communication
        # stays the owner of the case (assigned_team). The role's team gets a task due at once.
        team = team_of(target_queue)
        role = duty_role(team, clock.now())
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE tickets
                SET status = 'escalated_human', priority = ?, assigned_team = ?, assigned_agent = ?,
                    escalated_to_human = 1, escalation_reason = ?, handoff_summary = ?, updated_at = ?
                WHERE id = ?
                """,
                (priority, OWNER_TEAM, role, reason, handoff_summary, now, ticket_id),
            )
            conn.execute(
                "INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (ticket_id, "Gemini Decision 1 / Voice Agent", "escalated_to_human",
                 f"Handed to {role}; {OWNER_TEAM} stays responsible for the guest. Reason: {reason}",
                 json.dumps({"team": team, "role": role, "reason": reason}), now),
            )
            conn.commit()
        await self.add_task(ticket_id, team=team, task=f"Take over the conversation with the guest ({reason[:160]})",
                            due=sla.task_due(team, priority, clock.now()), actor="Arbio AI Voice Agent")
        ticket = self.get_ticket(ticket_id)
        if ticket is None:
            raise RuntimeError(f"ticket {ticket_id} was escalated but cannot be read back")
        await self.event_hub.publish("ticket.escalated", ticket)
        return ticket

    # ---------- Live call helpers ----------

    PRIORITY_RANK = sla.RANK

    async def add_event(
        self, ticket_id: str, *, actor: str, event_type: str, message: str, metadata: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (ticket_id, actor, event_type, message, json.dumps(metadata or {}), now),
            )
            conn.execute("UPDATE tickets SET updated_at = ? WHERE id = ?", (now, ticket_id))
            conn.commit()
        ticket = self.get_ticket(ticket_id)
        if ticket:
            await self.event_hub.publish("ticket.updated", ticket)
        return ticket

    async def raise_priority(self, ticket_id: str, priority: str, reason: str) -> dict[str, Any] | None:
        """Only ever raises a ticket's priority, never lowers it."""
        ticket = self.get_ticket(ticket_id)
        if not ticket or self.PRIORITY_RANK.get(priority, 0) <= self.PRIORITY_RANK.get(ticket["priority"], 0):
            return ticket
        with self._conn() as conn:
            conn.execute("UPDATE tickets SET priority = ?, sla_minutes = ? WHERE id = ?",
                         (priority, self.sla_for(priority, ticket["created_at"]), ticket_id))
            conn.commit()
        return await self.add_event(
            ticket_id, actor="Gemini Decision 1", event_type="priority_raised",
            message=f"Priority {ticket['priority']} -> {priority}: {reason}", metadata={"priority": priority},
        )

    async def add_task(self, ticket_id: str, *, team: str, task: str, due: str, actor: str = "Arbio AI Voice Agent") -> dict[str, Any] | None:
        """A piece of work a team owes on this case, with a due time. Shown on the board as an open task.
        Same team + same topic as an open task on the case: that task is updated instead (no duplicates)."""
        ticket, _, _ = await self.upsert_task(ticket_id, team=team, task=task, due=due, actor=actor)
        return ticket

    def find_duplicate_task(self, ticket_id: str, team: str, task: str, staff_booking_id: int | None = None) -> dict[str, Any] | None:
        t = self.get_ticket(ticket_id)
        if not t:
            return None
        new_topics = task_topics(task)
        for e in reversed(t.get("events", [])):
            if e["event_type"] != "task":
                continue
            m = e["metadata"] or {}
            if m.get("done") or m.get("team") != team:
                continue
            if staff_booking_id is not None and m.get("staff_booking_id") not in (None, staff_booking_id):
                continue   # another staff booking (e.g. a second towel change): its own task
            if staff_booking_id is None and m.get("staff_booking_id") is not None and not (new_topics & SERVICE_TOPICS):
                continue
            if same_task(task, m.get("task", "")):
                return e
        return None

    async def upsert_task(self, ticket_id: str, *, team: str, task: str, due: str, actor: str = "Arbio AI Voice Agent",
                          staff_booking_id: int | None = None) -> tuple[dict[str, Any] | None, int | None, bool]:
        """(ticket, task_event_id, merged). merged=True when an open task of the same team and topic was updated."""
        from app.sim_clock import clock
        async with self._lock("task", ticket_id):
            dup = self.find_duplicate_task(ticket_id, team, task, staff_booking_id)
            if dup:
                meta = dict(dup["metadata"] or {})
                if meta.get("staff_booking_id") is not None and staff_booking_id is None:
                    # The staff schedule's task is the truth about the time: keep it, add Mia's words as a note.
                    notes = (meta.get("notes") or [])[-4:] + [task[:200]]
                    meta.update(notes=notes)
                    message = dup["message"]
                else:
                    meta.update(task=task, due=due, chased=False, rescheduled_from=meta.get("due") if meta.get("due") != due else None)
                    if staff_booking_id is not None:
                        meta["staff_booking_id"] = staff_booking_id
                    message = f"TASK for {team} (due {due}): {task}"
                with self._conn() as conn:
                    conn.execute("UPDATE ticket_events SET metadata_json = ?, message = ? WHERE id = ?",
                                 (json.dumps(meta), message, dup["id"]))
                    conn.commit()
                t = await self.add_event(ticket_id, actor=actor, event_type="task_updated",
                                         message=f"Task #{dup['id']} for {team} updated (same job, no second task): {task[:160]}",
                                         metadata={"task_event_id": dup["id"]})
                return t, dup["id"], True
            meta = {"team": team, "task": task, "due": due, "done": False, "created_sim": clock.now().isoformat()}
            if staff_booking_id is not None:
                meta["staff_booking_id"] = staff_booking_id
            t = await self.add_event(ticket_id, actor=actor, event_type="task",
                                     message=f"TASK for {team} (due {due}): {task}", metadata=meta)
            return t, self.last_task_id(ticket_id), False

    async def set_task_done(self, ticket_id: str, task_event_id: int, outcome: str, actor: str = "Arbio case worker") -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT metadata_json FROM ticket_events WHERE id = ? AND ticket_id = ? AND event_type = 'task'",
                               (task_event_id, ticket_id)).fetchone()
            if not row:
                return None
            meta = json.loads(row["metadata_json"] or "{}")
            meta.update(done=True, outcome=outcome)
            conn.execute("UPDATE ticket_events SET metadata_json = ? WHERE id = ?", (json.dumps(meta), task_event_id))
            conn.commit()
        return await self.add_event(ticket_id, actor=actor, event_type="task_done",
                                    message=f"DONE: {meta.get('task', '')[:120]} -> {outcome}", metadata={"task_event_id": task_event_id})

    def last_task_id(self, ticket_id: str) -> int | None:
        with self._conn() as conn:
            row = conn.execute("SELECT MAX(id) AS id FROM ticket_events WHERE ticket_id = ? AND event_type = 'task'",
                               (ticket_id,)).fetchone()
        return row["id"] if row else None

    async def reschedule_task(self, ticket_id: str, task_event_id: int, *, task: str, due: str,
                              actor: str = "Arbio staff schedule") -> dict[str, Any] | None:
        """A team task whose slot moved (staff schedule bump): new text and due time, old one kept in the timeline."""
        with self._conn() as conn:
            row = conn.execute("SELECT metadata_json FROM ticket_events WHERE id = ? AND ticket_id = ? AND event_type = 'task'",
                               (task_event_id, ticket_id)).fetchone()
            if not row:
                return None
            meta = json.loads(row["metadata_json"] or "{}")
            old_due = meta.get("due")
            meta.update(task=task, due=due, chased=False, rescheduled_from=old_due)
            conn.execute("UPDATE ticket_events SET metadata_json = ?, message = ? WHERE id = ?",
                         (json.dumps(meta), f"TASK for {meta.get('team')} (due {due}): {task}", task_event_id))
            conn.commit()
        return await self.add_event(ticket_id, actor=actor, event_type="task_rescheduled",
                                    message=f"Task #{task_event_id} moved: due {old_due} -> {due}", metadata={"task_event_id": task_event_id})

    async def set_task_meta(self, task_event_id: int, **fields: Any) -> None:
        with self._conn() as conn:
            row = conn.execute("SELECT metadata_json FROM ticket_events WHERE id = ?", (task_event_id,)).fetchone()
            if row:
                meta = json.loads(row["metadata_json"] or "{}")
                meta.update(fields)
                conn.execute("UPDATE ticket_events SET metadata_json = ? WHERE id = ?", (json.dumps(meta), task_event_id))
                conn.commit()

    # ---------- Guest message thread (all channels after the call: messages, replay events) ----------

    async def add_message(self, booking_code: str, *, direction: str, sender: str, text: str, sim_at: str) -> dict[str, Any]:
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO guest_messages (booking_code, sim_at, direction, sender, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (booking_code, sim_at, direction, sender, text, utc_now_iso()))
            conn.commit()
            msg = {"id": cur.lastrowid, "booking_code": booking_code, "sim_at": sim_at, "direction": direction,
                   "sender": sender, "text": text}
        if direction == "out":
            self.emergencies.guest_told(booking_code, datetime.fromisoformat(sim_at))
        await self.event_hub.publish("message.new", msg)
        return msg

    def messages(self, booking_code: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = _clamp(limit, MAX_LIST)
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM guest_messages WHERE booking_code = ? ORDER BY id DESC LIMIT ?",
                                (booking_code, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    async def ensure_case(self, booking_code: str, **create: Any) -> str:
        """The guest's open case, created once. Everything (call, chat, back office, replay) goes through here,
        under a per-guest lock, so one problem never ends up in two cases."""
        async with self._lock("case", booking_code):
            cases = self.open_cases(booking_code)
            if cases:
                return cases[0]["id"]
            t = await self.create_or_update_ticket(booking_code=booking_code, **create)
            return t["id"]

    def open_cases(self, booking_code: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM tickets WHERE booking_code = ? AND status != 'resolved' ORDER BY updated_at DESC", (booking_code,))]
        return [t for t in (self.get_ticket(i) for i in ids) if t]

    async def clear_all(self) -> int:
        """Delete every case, its timeline and the decision log (demo reset)."""
        with self._conn() as conn:
            n = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
            conn.execute("DELETE FROM ticket_events")
            conn.execute("DELETE FROM tickets")
            conn.execute("DELETE FROM decision_logs")
            conn.execute("DELETE FROM mia_conversations")
            conn.execute("DELETE FROM guest_messages")
            self.schedule.clear(conn)
            self.records.clear(conn)
            conn.commit()
        await self.event_hub.publish("tickets.cleared", {"deleted": n})
        await self.schedule.publish()
        return n

    # ---------- Mia's own memory ----------

    def save_conversation(self, *, call_id: str, booking_code: str, guest_name: str | None, mode: str, started_at: str,
                          ticket_id: str | None, escalated: bool, summary: str, transcript: list[tuple[str, str]]) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO mia_conversations (call_id, booking_code, guest_name, mode, started_at, ended_at, "
                "ticket_id, escalated, summary, transcript_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (call_id, booking_code, guest_name, mode, started_at, utc_now_iso(), ticket_id, int(escalated), summary,
                 json.dumps(transcript, ensure_ascii=False)),
            )
            conn.commit()

    def recent_conversations(self, booking_code: str, limit: int = 3) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT call_id, mode, started_at, ticket_id, escalated, summary FROM mia_conversations "
                "WHERE booking_code = ? ORDER BY started_at DESC LIMIT ?", (booking_code, _clamp(limit, 50))).fetchall()
        return [dict(r) for r in rows]

    # ---------- Decision Logs ----------

    async def record_decision(
        self,
        *,
        call_id: str,
        booking_code: str | None,
        ticket_id: str | None,
        model: str,
        source: str,
        transcript_excerpt: str,
        recommended_path: str,
        recommended_priority: str,
        should_escalate: bool,
        escalation_triggers: list[str],
        answers: dict[str, Any],
        latency_ms: int,
    ) -> dict[str, Any]:
        from app.security import redact_codes
        transcript_excerpt = redact_codes(transcript_excerpt or "")
        now = utc_now_iso()
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO decision_logs (
                    call_id, booking_code, ticket_id, model, source, transcript_excerpt,
                    recommended_path, recommended_priority, should_escalate,
                    escalation_triggers_json, answers_json, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    call_id,
                    booking_code,
                    ticket_id,
                    model,
                    source,
                    transcript_excerpt,
                    recommended_path,
                    recommended_priority,
                    1 if should_escalate else 0,
                    json.dumps(escalation_triggers),
                    json.dumps(answers),
                    latency_ms,
                    now,
                ),
            )
            log_id = cur.lastrowid
            conn.commit()

        payload = {
            "id": log_id,
            "call_id": call_id,
            "booking_code": booking_code,
            "ticket_id": ticket_id,
            "model": model,
            "source": source,
            "transcript_excerpt": transcript_excerpt,
            "recommended_path": recommended_path,
            "recommended_priority": recommended_priority,
            "should_escalate": should_escalate,
            "escalation_triggers": escalation_triggers,
            "answers": answers,
            "latency_ms": latency_ms,
            "created_at": now,
        }
        await self.event_hub.publish("decision.evaluated", payload)
        return payload

    def list_decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        limit = _clamp(limit, MAX_LIST)
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM decision_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["should_escalate"] = bool(d["should_escalate"])
                d["escalation_triggers"] = json.loads(d.pop("escalation_triggers_json") or "[]")
                d["answers"] = json.loads(d.pop("answers_json") or "{}")
                out.append(d)
            return out

    # ---------- Support console actions (a person on the dashboard) ----------

    def booking_tickets(self, booking_code: str, limit: int = 20) -> list[dict[str, Any]]:
        """Every case of one booking (open and resolved), newest first, with the full timeline."""
        with self._conn() as conn:
            ids = [r["id"] for r in conn.execute(
                "SELECT id FROM tickets WHERE booking_code = ? ORDER BY updated_at DESC LIMIT ?", (booking_code, _clamp(limit, 50)))]
        return [t for t in (self.get_ticket(i) for i in ids) if t]

    async def set_priority(self, ticket_id: str, priority: str, *, actor: str, reason: str = "") -> dict[str, Any] | None:
        """A person may raise or lower a case's priority (Decision 1 only ever raises it)."""
        if priority not in VALID_PRIORITIES:
            raise ValueError(f"priority must be one of {list(VALID_PRIORITIES)}")
        ticket = self.get_ticket(ticket_id)
        if not ticket:
            return None
        if ticket["priority"] == priority:
            return ticket
        with self._conn() as conn:
            conn.execute("UPDATE tickets SET priority = ?, sla_minutes = ? WHERE id = ?",
                         (priority, self.sla_for(priority, ticket["created_at"]), ticket_id))
            conn.commit()
        msg = f"Priority {ticket['priority']} -> {priority} (set by {actor})" + (f": {reason}" if reason else "")
        return await self.add_event(ticket_id, actor=actor, event_type="priority_set", message=msg[:600],
                                    metadata={"priority": priority, "from": ticket["priority"]})

    async def assign(self, ticket_id: str, *, actor: str, team: str | None = None, agent: str | None = None) -> dict[str, Any] | None:
        """Reassign a case to a team and/or a person."""
        ticket = self.get_ticket(ticket_id)
        if not ticket:
            return None
        team, agent = (team or "").strip()[:120] or None, (agent or "").strip()[:120] or None
        if not team and not agent:
            return ticket
        with self._conn() as conn:
            conn.execute("UPDATE tickets SET assigned_team = COALESCE(?, assigned_team), assigned_agent = COALESCE(?, assigned_agent) "
                         "WHERE id = ?", (team, agent, ticket_id))
            conn.commit()
        parts = [f"team {team}" if team else "", agent or ""]
        return await self.add_event(ticket_id, actor=actor, event_type="staff_assigned",
                                    message=f"Reassigned to {' · '.join(p for p in parts if p)} by {actor}",
                                    metadata={"team": team, "agent": agent})

    async def add_staff_note(self, ticket_id: str, text: str, *, actor: str) -> dict[str, Any] | None:
        """An internal note on the case (never shown to the guest)."""
        if not self.get_ticket(ticket_id):
            return None
        from app.security import redact_codes
        return await self.add_event(ticket_id, actor=actor, event_type="staff_note", message=redact_codes(text)[:1000])


# ---------------------------------------------------------------- what the guest may see of the teams' work

GUEST_STEP = {
    "en": {"property_management": "Our maintenance team takes care of it", "cleaning_partner": "Our cleaning team comes",
           "guest_experience": "Our guest experience team gets back to you", "guest_communication": "We get back to you",
           "central_ops": "Our booking team confirms the change", "finops": "Our payments team handles it",
           "by": "by", "today": "today", "tomorrow": "tomorrow", "within": "within"},
    "de": {"property_management": "Unser Technik-Team kümmert sich darum", "cleaning_partner": "Unser Reinigungsteam kommt",
           "guest_experience": "Unser Guest-Experience-Team meldet sich", "guest_communication": "Wir melden uns bei Ihnen",
           "central_ops": "Unser Buchungsteam bestätigt die Änderung", "finops": "Unser Zahlungsteam kümmert sich darum",
           "by": "bis", "today": "heute", "tomorrow": "morgen", "within": "innerhalb von"},
    "pl": {"property_management": "Nasz zespół techniczny się tym zajmie", "cleaning_partner": "Przyjdzie nasz zespół sprzątający",
           "guest_experience": "Nasz zespół obsługi gości odezwie się", "guest_communication": "Odezwiemy się",
           "central_ops": "Nasz zespół rezerwacji potwierdzi zmianę", "finops": "Nasz dział płatności się tym zajmie",
           "by": "do", "today": "dziś", "tomorrow": "jutro", "within": "w ciągu"},
    "fr": {"property_management": "Notre équipe technique s'en occupe", "cleaning_partner": "Notre équipe de ménage passe",
           "guest_experience": "Notre équipe expérience client vous recontacte", "guest_communication": "Nous revenons vers vous",
           "central_ops": "Notre équipe réservations confirme le changement", "finops": "Notre service paiements s'en occupe",
           "by": "d'ici", "today": "aujourd'hui", "tomorrow": "demain", "within": "sous"},
    "es": {"property_management": "Nuestro equipo técnico se encarga", "cleaning_partner": "Nuestro equipo de limpieza pasa",
           "guest_experience": "Nuestro equipo de atención al huésped le contacta", "guest_communication": "Le contactamos",
           "central_ops": "Nuestro equipo de reservas confirma el cambio", "finops": "Nuestro equipo de pagos se encarga",
           "by": "antes de", "today": "hoy", "tomorrow": "mañana", "within": "en"},
    "it": {"property_management": "Il nostro team tecnico se ne occupa", "cleaning_partner": "Passa il nostro team di pulizie",
           "guest_experience": "Il nostro team assistenza ospiti la ricontatta", "guest_communication": "La ricontattiamo",
           "central_ops": "Il nostro team prenotazioni conferma la modifica", "finops": "Il nostro ufficio pagamenti se ne occupa",
           "by": "entro", "today": "oggi", "tomorrow": "domani", "within": "entro"},
}
LANG_CODE = {"English": "en", "German": "de", "Polish": "pl", "French": "fr", "Spanish": "es", "Italian": "it"}
INTERNAL_TASK = re.compile(r"^\s*(review needed|approve|evaluate|check if|internal|chase)|P\(yes\)|decision 1", re.I)


def _guest_due(due: str, w: dict[str, str]) -> str:
    d = (due or "").strip()
    d = re.sub(r"(?i)\btoday\b", w["today"], d)
    d = re.sub(r"(?i)\btomorrow\b", w["tomorrow"], d)
    d = re.sub(r"(?i)\bwithin\b", w["within"], d)
    return d


def guest_steps(events: list[dict[str, Any]], language: str | None = "en") -> list[dict[str, Any]]:
    """The teams' open tasks as a guest may see them: guest wording in the guest's language, with the time; never the
    internal task text (vendor and other guests' names, review tasks, probabilities). One line per team and time."""
    code = LANG_CODE.get(language or "", language if language in GUEST_STEP else "en")
    w = GUEST_STEP.get(code, GUEST_STEP["en"])
    out, seen = [], set()
    for e in sorted((e for e in events if e.get("event_type") == "task"), key=lambda e: e.get("id") or 0):
        m = e.get("metadata") or {}
        if m.get("done") or m.get("is_chase") or e.get("actor") in ("Gemini Decision 1",) or INTERNAL_TASK.search(m.get("task") or ""):
            continue
        team = m.get("team")
        if team not in w:
            continue
        key = (team, (m.get("due") or "").strip().lower())
        if key in seen:
            continue
        seen.add(key)
        raw = (m.get("due") or "").strip()
        mt = re.fullmatch(r"(?i)(today|tomorrow)\s+(\d{1,2}[:.]\d{2})", raw)
        when = f"{w[mt.group(1).lower()]} {w['by']} {mt.group(2)}" if mt else (f"{w['by']} {_guest_due(raw, w)}" if raw else "")
        out.append({"id": e.get("id"), "team": team, "due": m.get("due"), "done": False,
                    "task": f"{w[team]} · {when}" if when else w[team]})
    return out


GUEST_TITLE_FALLBACK = {"en": "Your request", "de": "Ihr Anliegen", "pl": "Twoje zgłoszenie", "fr": "Votre demande",
                        "es": "Su solicitud", "it": "La sua richiesta"}


def guest_title(title: str, language: str | None = "en") -> str:
    """A case title as the guest may see it: Arbio's category, never escalation reasons, scores or names."""
    code = LANG_CODE.get(language or "", language if language in GUEST_TITLE_FALLBACK else "en")
    t = (title or "").strip()
    if not t or t.lower().startswith(("escalated", "guest case", "guest request")) or re.search(r"P\(|angry|frustrat|flag", t, re.I):
        return GUEST_TITLE_FALLBACK.get(code, GUEST_TITLE_FALLBACK["en"])
    return t.split(" · ")[0][:80]


# ---------------------------------------------------------------- the guest's "My requests" timeline

# What a guest may read about their case, in their language. Built from a whitelist of event types and a few
# metadata fields (times, prices, dates). Never from event messages: those hold vendor and staff-schedule names,
# other guests' cases, priorities, Decision 1 scores and supervisor notes.
GUEST_TL = {
    "en": {"opened": "Mia opened your request", "contact": "Mia contacted our team for you", "update": "Mia sent you an update",
           "clean_booked": "Cleaning booked", "tech_booked": "Technician booked", "linen_booked": "Fresh linen and towels booked",
           "free": "Free of charge", "requested": "Our team confirms the time with you",
           "express_cleaning": "Express cleaning booked", "towel_change": "Towel change booked", "cancelled": "Booking cancelled",
           "moved": "Moved to {to}", "moved_why": "An urgent job came first",
           "extend": "Stay extended", "extend_until": "Until {d}", "late_checkout": "Late check-out", "early_checkin": "Early check-in",
           "stay_requested": "Requested · answer today", "stay_declined": "Not possible", "payment": "Payment link sent", "code": "New door code sent", "code_where": "By SMS · also on this page",
           "access": "Check-in instructions sent", "unlock": "Door opened remotely", "unlock_detail": "Open for 15 seconds",
           "credit": "Credit approved", "credit_detail": "Back on your card in 3–5 business days",
           "handoff": "{name} from our support team took over", "handoff_team": "A colleague from our support team took over", "handoff_detail": "They already know everything",
           "colleague": "A colleague is working on it", "waiting": "Waiting for our team", "resolved": "Resolved",
           "done": "Done", "noise": "We asked the neighbours for quiet"},
    "de": {"opened": "Mia hat Ihr Anliegen aufgenommen", "contact": "Mia hat unser Team für Sie kontaktiert", "update": "Mia hat Ihnen geschrieben",
           "clean_booked": "Reinigung gebucht", "tech_booked": "Techniker gebucht", "linen_booked": "Frische Wäsche und Handtücher gebucht",
           "free": "Kostenlos", "requested": "Unser Team bestätigt Ihnen die Uhrzeit",
           "express_cleaning": "Express-Reinigung gebucht", "towel_change": "Handtuchwechsel gebucht", "cancelled": "Buchung storniert",
           "moved": "Verschoben auf {to}", "moved_why": "Ein dringender Einsatz ging vor",
           "extend": "Aufenthalt verlängert", "extend_until": "Bis {d}", "late_checkout": "Später Check-out", "early_checkin": "Früher Check-in",
           "stay_requested": "Angefragt · Antwort heute", "stay_declined": "Nicht möglich", "payment": "Zahlungslink gesendet", "code": "Neuer Türcode gesendet", "code_where": "Per SMS · auch auf dieser Seite",
           "access": "Check-in-Anleitung gesendet", "unlock": "Tür aus der Ferne geöffnet", "unlock_detail": "15 Sekunden offen",
           "credit": "Gutschrift bestätigt", "credit_detail": "In 3–5 Werktagen auf Ihrer Karte",
           "handoff": "{name} aus unserem Support-Team hat übernommen", "handoff_team": "Eine Kollegin aus unserem Support-Team hat übernommen", "handoff_detail": "Weiß bereits alles",
           "colleague": "Ein Kollege kümmert sich darum", "waiting": "Wartet auf unser Team", "resolved": "Erledigt",
           "done": "Erledigt", "noise": "Wir haben die Nachbarn um Ruhe gebeten"},
    "pl": {"opened": "Mia przyjęła Twoje zgłoszenie", "contact": "Mia skontaktowała się z naszym zespołem", "update": "Mia wysłała Ci wiadomość",
           "clean_booked": "Sprzątanie zarezerwowane", "tech_booked": "Technik zarezerwowany", "linen_booked": "Świeża pościel i ręczniki zarezerwowane",
           "free": "Bezpłatnie", "requested": "Nasz zespół potwierdzi godzinę",
           "express_cleaning": "Ekspresowe sprzątanie zarezerwowane", "towel_change": "Wymiana ręczników zarezerwowana", "cancelled": "Rezerwacja anulowana",
           "moved": "Przeniesione na {to}", "moved_why": "Najpierw pilne zgłoszenie",
           "extend": "Pobyt przedłużony", "extend_until": "Do {d}", "late_checkout": "Późne wymeldowanie", "early_checkin": "Wcześniejsze zameldowanie",
           "stay_requested": "Zgłoszone · odpowiedź dzisiaj", "stay_declined": "Niemożliwe", "payment": "Link do płatności wysłany", "code": "Nowy kod do drzwi wysłany", "code_where": "SMS-em · także na tej stronie",
           "access": "Instrukcje zameldowania wysłane", "unlock": "Drzwi otwarte zdalnie", "unlock_detail": "Otwarte przez 15 sekund",
           "credit": "Rekompensata przyznana", "credit_detail": "Zwrot na kartę w 3–5 dni roboczych",
           "handoff": "{name} z naszego zespołu wsparcia przejmuje sprawę", "handoff_team": "Osoba z naszego zespołu wsparcia przejmuje sprawę", "handoff_detail": "Zna już wszystkie szczegóły",
           "colleague": "Zajmuje się tym nasz pracownik", "waiting": "Czeka na nasz zespół", "resolved": "Rozwiązane",
           "done": "Gotowe", "noise": "Poprosiliśmy sąsiadów o ciszę"},
    "fr": {"opened": "Mia a pris en charge votre demande", "contact": "Mia a contacté notre équipe pour vous", "update": "Mia vous a écrit",
           "clean_booked": "Ménage réservé", "tech_booked": "Technicien réservé", "linen_booked": "Linge et serviettes propres réservés",
           "free": "Gratuit", "requested": "Notre équipe vous confirme l'heure",
           "express_cleaning": "Ménage express réservé", "towel_change": "Changement de serviettes réservé", "cancelled": "Réservation annulée",
           "moved": "Déplacé à {to}", "moved_why": "Une urgence est passée avant",
           "extend": "Séjour prolongé", "extend_until": "Jusqu'au {d}", "late_checkout": "Départ tardif", "early_checkin": "Arrivée anticipée",
           "stay_requested": "Demandé · réponse aujourd'hui", "stay_declined": "Pas possible", "payment": "Lien de paiement envoyé", "code": "Nouveau code de porte envoyé", "code_where": "Par SMS · aussi sur cette page",
           "access": "Instructions d'arrivée envoyées", "unlock": "Porte ouverte à distance", "unlock_detail": "Ouverte 15 secondes",
           "credit": "Geste commercial accordé", "credit_detail": "Sur votre carte sous 3 à 5 jours ouvrés",
           "handoff": "{name} de notre équipe support a pris le relais", "handoff_team": "Un collègue de notre équipe support a pris le relais", "handoff_detail": "Connaît déjà tout le dossier",
           "colleague": "Un collègue s'en occupe", "waiting": "En attente de notre équipe", "resolved": "Résolu",
           "done": "Terminé", "noise": "Nous avons demandé le calme aux voisins"},
    "es": {"opened": "Mia ha registrado su solicitud", "contact": "Mia ha contactado a nuestro equipo", "update": "Mia le ha escrito",
           "clean_booked": "Limpieza reservada", "tech_booked": "Técnico reservado", "linen_booked": "Ropa de cama y toallas limpias reservadas",
           "free": "Sin coste", "requested": "Nuestro equipo le confirma la hora",
           "express_cleaning": "Limpieza exprés reservada", "towel_change": "Cambio de toallas reservado", "cancelled": "Reserva cancelada",
           "moved": "Cambiado a las {to}", "moved_why": "Primero hubo una urgencia",
           "extend": "Estancia ampliada", "extend_until": "Hasta el {d}", "late_checkout": "Salida tardía", "early_checkin": "Entrada anticipada",
           "stay_requested": "Solicitado · respuesta hoy", "stay_declined": "No es posible", "payment": "Enlace de pago enviado", "code": "Nuevo código de puerta enviado", "code_where": "Por SMS · también en esta página",
           "access": "Instrucciones de llegada enviadas", "unlock": "Puerta abierta a distancia", "unlock_detail": "Abierta 15 segundos",
           "credit": "Compensación aprobada", "credit_detail": "En su tarjeta en 3–5 días hábiles",
           "handoff": "{name}, de nuestro equipo de soporte, se ha hecho cargo", "handoff_team": "Un compañero de nuestro equipo de soporte se ha hecho cargo", "handoff_detail": "Ya conoce todos los detalles",
           "colleague": "Un compañero se está ocupando", "waiting": "Esperando a nuestro equipo", "resolved": "Resuelto",
           "done": "Hecho", "noise": "Hemos pedido silencio a los vecinos"},
    "it": {"opened": "Mia ha preso in carico la sua richiesta", "contact": "Mia ha contattato il nostro team", "update": "Mia le ha scritto",
           "clean_booked": "Pulizia prenotata", "tech_booked": "Tecnico prenotato", "linen_booked": "Biancheria e asciugamani puliti prenotati",
           "free": "Gratuito", "requested": "Il nostro team le conferma l'orario",
           "express_cleaning": "Pulizia express prenotata", "towel_change": "Cambio asciugamani prenotato", "cancelled": "Prenotazione annullata",
           "moved": "Spostato alle {to}", "moved_why": "Prima c'era un intervento urgente",
           "extend": "Soggiorno prolungato", "extend_until": "Fino al {d}", "late_checkout": "Check-out posticipato", "early_checkin": "Check-in anticipato",
           "stay_requested": "Richiesto · risposta oggi", "stay_declined": "Non possibile", "payment": "Link di pagamento inviato", "code": "Nuovo codice della porta inviato", "code_where": "Via SMS · anche su questa pagina",
           "access": "Istruzioni di arrivo inviate", "unlock": "Porta aperta da remoto", "unlock_detail": "Aperta per 15 secondi",
           "credit": "Rimborso approvato", "credit_detail": "Sulla sua carta in 3–5 giorni lavorativi",
           "handoff": "{name} del nostro team di assistenza ha preso in carico", "handoff_team": "Un collega del nostro team di assistenza ha preso in carico", "handoff_detail": "Conosce già tutti i dettagli",
           "colleague": "Un collega se ne sta occupando", "waiting": "In attesa del nostro team", "resolved": "Risolto",
           "done": "Fatto", "noise": "Abbiamo chiesto silenzio ai vicini"},
}
GUEST_TEAM = {
    "en": ("{t} picked it up", {"property_management": "Our maintenance team", "cleaning_partner": "Our cleaning team",
           "guest_experience": "Our guest experience team", "guest_communication": "Our support team", "central_ops": "Our booking team",
           "finops": "Our payments team"}),
    "de": ("{t} hat übernommen", {"property_management": "Unser Technik-Team", "cleaning_partner": "Unser Reinigungsteam",
           "guest_experience": "Unser Guest-Experience-Team", "guest_communication": "Unser Support-Team", "central_ops": "Unser Buchungsteam",
           "finops": "Unser Zahlungsteam"}),
    "pl": ("{t} zajmuje się sprawą", {"property_management": "Nasz zespół techniczny", "cleaning_partner": "Nasz zespół sprzątający",
           "guest_experience": "Nasz zespół obsługi gości", "guest_communication": "Nasz zespół wsparcia", "central_ops": "Nasz zespół rezerwacji",
           "finops": "Nasz dział płatności"}),
    "fr": ("{t} a pris le relais", {"property_management": "Notre équipe technique", "cleaning_partner": "Notre équipe de ménage",
           "guest_experience": "Notre équipe expérience client", "guest_communication": "Notre équipe support", "central_ops": "Notre équipe réservations",
           "finops": "Notre service paiements"}),
    "es": ("{t} se ha hecho cargo", {"property_management": "Nuestro equipo técnico", "cleaning_partner": "Nuestro equipo de limpieza",
           "guest_experience": "Nuestro equipo de atención al huésped", "guest_communication": "Nuestro equipo de soporte",
           "central_ops": "Nuestro equipo de reservas", "finops": "Nuestro equipo de pagos"}),
    "it": ("{t} se ne sta occupando", {"property_management": "Il nostro team tecnico", "cleaning_partner": "Il nostro team di pulizie",
           "guest_experience": "Il nostro team assistenza ospiti", "guest_communication": "Il nostro team di supporto",
           "central_ops": "Il nostro team prenotazioni", "finops": "Il nostro ufficio pagamenti"}),
}
GUEST_LANGS = tuple(GUEST_TL)
_SERVICE_KIND = {"express cleaning": "express_cleaning", "towel change": "towel_change"}


def guest_lang(language: str | None) -> str:
    """'German' / 'de' / None -> a supported two-letter code (English when unknown)."""
    code = LANG_CODE.get(language or "", (language or "").lower()[:2])
    return code if code in GUEST_TL else "en"


def _when(value: str | None, code: str, today: datetime | None = None) -> tuple[str, str]:
    """('13:45', 'today') from 'Sat 28.11. 13:45' or an ISO time, relative to the simulated calendar."""
    from app.sim_clock import clock
    v = str(value or "").strip()
    w = GUEST_STEP.get(code, GUEST_STEP["en"])
    try:
        t = datetime.fromisoformat(v)
        hm, day, month = t.strftime("%H:%M"), t.day, t.month
    except ValueError:
        m = re.search(r"(\d{1,2})\.(\d{1,2})\.\s*(\d{1,2}:\d{2})", v)
        if not m:
            m2 = re.search(r"\d{1,2}:\d{2}", v)
            return (m2.group(0) if m2 else v[:16]), ""
        day, month, hm = int(m.group(1)), int(m.group(2)), m.group(3)
    now = today or clock.now()
    if (day, month) == (now.day, now.month):
        return hm, w["today"]
    nxt = now.date().fromordinal(now.date().toordinal() + 1)
    if (day, month) == (nxt.day, nxt.month):
        return hm, w["tomorrow"]
    return hm, f"{day:02d}.{month:02d}."


def _first_name(agent: str | None) -> str:
    name = re.sub(r"\s*\(.*$", "", str(agent or "")).strip()
    return (name.split() or [""])[0][:40]


def _step_text(step: dict[str, Any], code: str) -> str:
    """guest_steps' line, with a staff-schedule time ('Sat 28.11. 10:30') said the way a guest says it ('today by 10:30')."""
    due = str(step.get("due") or "")
    w = GUEST_STEP[code]
    if re.search(r"\d{1,2}\.\d{1,2}\.\s*\d{1,2}:\d{2}", due) and step.get("team") in w:
        hm, day = _when(due, code)
        when = f"{day} {w['by']} {hm}" if day in (w["today"], w["tomorrow"]) else f"{w['by']} {day} {hm}"
        return f"{w[step['team']]} · {when}".replace("  ", " ")
    return step["task"]


def guest_timeline(events: list[dict[str, Any]], language: str | None = "en") -> list[dict[str, Any]]:
    """The case as the guest may follow it: one line per step, oldest first. A step that did something real (a
    booking, a code, a credit, a colleague) carries a confirmation card {label, value, detail}."""
    code = guest_lang(language)
    w, steps = GUEST_TL[code], GUEST_STEP[code]
    tasks = {e.get("id"): e for e in events if e.get("event_type") == "task"}
    safe_tasks = {s["id"]: s for s in guest_steps(events, code)}
    out: list[dict[str, Any]] = []

    def add(e: dict[str, Any], kind: str, text: str, card: dict[str, Any] | None = None) -> None:
        item = {"id": e.get("id"), "at": e.get("created_at"), "kind": kind, "text": text}
        if card:
            item["card"] = card
        out.append(item)

    seen_contact = False
    for e in sorted(events, key=lambda e: e.get("id") or 0):
        et, m = str(e.get("event_type") or ""), e.get("metadata") or {}
        if et == "ticket_created":
            add(e, "opened", w["opened"])
        elif et == "task":
            s = safe_tasks.get(e.get("id"))
            if s:
                line, names = GUEST_TEAM[code]
                add(e, "team", line.format(t=names.get(s["team"], names["guest_communication"])))
        elif et == "task_done":
            t = tasks.get(m.get("task_event_id"))
            team = ((t or {}).get("metadata") or {}).get("team")
            if team in steps:
                add(e, "done", f"{w['done']} · {steps[team]}")
        elif et == "contact" and not seen_contact:
            seen_contact = True   # once: the guest needs to know Mia is on it, not every call she made
            add(e, "working", w["contact"])
        elif et == "guest_update":
            add(e, "update", w["update"])
        elif et == "service_booked":
            kind = _SERVICE_KIND.get(str(m.get("service") or m.get("booked") or "").lower(), "express_cleaning")
            hm, day = _when(m.get("slot_iso") or m.get("slot"), code)
            price = m.get("price_eur")
            detail = " · ".join(x for x in (day, f"€{price}" if isinstance(price, (int, float)) else "") if x)
            add(e, "service", f"{w[kind]} · {day} {hm}".strip(), {"label": w[kind], "value": hm, "detail": detail})
        elif et in ("action:dispatch_maintenance", "action:dispatch_housekeeping"):
            tech = et.endswith("maintenance") or m.get("resource_kind") == "technician"
            label = w["tech_booked"] if tech else w["clean_booked"]
            if m.get("status") == "booked" and m.get("slot"):
                hm, day = _when(m.get("slot"), code)
                until = str(m.get("until") or "")[:5]
                window = f"{hm}–{until}" if re.fullmatch(r"\d{1,2}:\d{2}", until) else ""
                add(e, "visit", f"{label} · {day} {hm}".strip(),
                    {"label": label, "value": hm, "detail": " · ".join(x for x in (day, window, w["free"]) if x)})
            else:
                add(e, "visit", f"{label} · {w['requested']}", {"label": label, "value": "", "detail": w["requested"]})
        elif et == "schedule_bumped":
            hm, day = _when(m.get("to"), code)
            text = w["moved"].format(to=f"{day} {hm}".strip())
            add(e, "moved", f"{text} · {w['moved_why']}", {"label": text, "value": hm, "detail": w["moved_why"]})
        elif et == "service_cancelled":
            add(e, "cancelled", w["cancelled"])
        elif et == "stay_change":
            kind = m.get("kind")
            price = m.get("price_eur")
            state = m.get("state", "confirmed")   # templates 1-3: requested until the cleaning partner answers
            money = f"€{price}" if isinstance(price, (int, float)) and price else ""
            if state != "confirmed":
                money = w["stay_requested"] if state == "requested" else w["stay_declined"]
            if kind == "extend":
                d = str(m.get("new_departure_day") or m.get("new_departure") or "")[:24]
                d = re.sub(r"^(\d{4})-(\d{2})-(\d{2}).*$", r"\3.\2.", d)
                add(e, "stay", f"{w['extend']} · {w['extend_until'].format(d=d)}",
                    {"label": w["extend"], "value": d, "detail": " · ".join(x for x in (money, w["payment"] if state == "confirmed" and money else "") if x)})
            elif kind in ("late_checkout", "early_checkin"):
                hm = str(m.get("requested") or "")[:5]
                add(e, "stay", f"{w[kind]} · {hm}",
                    {"label": w[kind], "value": hm, "detail": " · ".join(x for x in (money, w["payment"] if state == "confirmed" and money else "") if x)})
        elif et == "access_sent":
            add(e, "access", w["access"], {"label": w["access"], "value": "", "detail": w["code_where"]})
        elif et == "action:reset_smart_lock_pin":
            add(e, "code", w["code"], {"label": w["code"], "value": "", "detail": w["code_where"]})
        elif et == "action:remote_unlock_door":
            add(e, "unlock", w["unlock"], {"label": w["unlock"], "value": "", "detail": w["unlock_detail"]})
        elif et == "action:apply_goodwill_credit" and isinstance(m.get("credit_eur"), (int, float)):
            add(e, "credit", f"{w['credit']} · €{m['credit_eur']}", {"label": w["credit"], "value": f"€{m['credit_eur']}",
                                                                   "detail": w["credit_detail"]})
        elif et == "action:send_noise_alert":
            add(e, "noise", w["noise"])
        elif et == "escalated_to_human":
            name = _first_name(m.get("human_agent"))
            text = w["handoff"].format(name=name) if name else w["handoff_team"]   # rule 2: usually a team role
            add(e, "handoff", text, {"label": text, "value": "", "detail": w["handoff_detail"]})
        elif et == "status_changed":
            st = m.get("status")
            if st == "resolved":
                add(e, "resolved", w["resolved"])
            elif st == "waiting_team":
                add(e, "waiting", w["waiting"])
            elif st in ("in_progress", "escalated_human") and not str(e.get("actor") or "").startswith(("Arbio", "Gemini")):
                add(e, "colleague", w["colleague"])
        elif et == "staff_assigned" and m.get("agent") and not str(m.get("agent")).startswith(("Queue", "Arbio")):
            add(e, "colleague", w["colleague"])
    return out


# A case's title for the guest, always in their language: the topic is recognised from the case (category and
# Arbio's title words), never Mia's free text shown as is.
GUEST_CASE_TITLE = {
    "en": {"heating": "Heating", "hot_water": "Hot water", "wifi": "Wi-Fi", "broken": "Something is broken", "access": "Getting in",
           "cleaning": "Cleaning", "towels": "Towels and linen", "noise": "Noise", "stay": "Change to your stay", "money": "Refund or credit",
           "danger": "Urgent safety issue", "question": "Your question", "request": "Your request"},
    "de": {"heating": "Heizung", "hot_water": "Warmwasser", "wifi": "WLAN", "broken": "Etwas ist kaputt", "access": "Zugang zur Wohnung",
           "cleaning": "Reinigung", "towels": "Handtücher und Bettwäsche", "noise": "Lärm", "stay": "Änderung Ihres Aufenthalts",
           "money": "Erstattung oder Gutschrift", "danger": "Dringendes Sicherheitsproblem", "question": "Ihre Frage", "request": "Ihr Anliegen"},
    "pl": {"heating": "Ogrzewanie", "hot_water": "Ciepła woda", "wifi": "Wi-Fi", "broken": "Coś jest zepsute", "access": "Wejście do mieszkania",
           "cleaning": "Sprzątanie", "towels": "Ręczniki i pościel", "noise": "Hałas", "stay": "Zmiana pobytu", "money": "Zwrot lub rekompensata",
           "danger": "Pilny problem z bezpieczeństwem", "question": "Twoje pytanie", "request": "Twoje zgłoszenie"},
    "fr": {"heating": "Chauffage", "hot_water": "Eau chaude", "wifi": "Wi-Fi", "broken": "Quelque chose est cassé", "access": "Accès au logement",
           "cleaning": "Ménage", "towels": "Serviettes et linge", "noise": "Bruit", "stay": "Modification du séjour",
           "money": "Remboursement ou geste commercial", "danger": "Problème de sécurité urgent", "question": "Votre question", "request": "Votre demande"},
    "es": {"heating": "Calefacción", "hot_water": "Agua caliente", "wifi": "Wi-Fi", "broken": "Algo está roto", "access": "Acceso al apartamento",
           "cleaning": "Limpieza", "towels": "Toallas y ropa de cama", "noise": "Ruido", "stay": "Cambio en su estancia",
           "money": "Reembolso o compensación", "danger": "Problema de seguridad urgente", "question": "Su pregunta", "request": "Su solicitud"},
    "it": {"heating": "Riscaldamento", "hot_water": "Acqua calda", "wifi": "Wi-Fi", "broken": "Qualcosa è rotto", "access": "Accesso all'appartamento",
           "cleaning": "Pulizia", "towels": "Asciugamani e biancheria", "noise": "Rumore", "stay": "Modifica del soggiorno",
           "money": "Rimborso o compensazione", "danger": "Problema di sicurezza urgente", "question": "La sua domanda", "request": "La sua richiesta"},
}
_TOPIC_WORDS = [
    ("danger", r"gas|smoke|fire|flood|danger|emergency|carbon"),
    ("access", r"\bcode\b|door|lock|key|access|get in|locked"),
    ("hot_water", r"hot water|shower|boiler"),
    ("heating", r"heat|radiator|cold flat|freez"),
    ("wifi", r"wi-?fi|internet|router"),
    ("towels", r"towel|linen|sheet"),
    ("cleaning", r"clean|dirty|hair|stain|smell|mould|mold"),
    ("noise", r"noise|loud|neighbou?r|party"),
    ("stay", r"extend|extension|late check|early check|stay longer|one more night|more nights"),
    ("money", r"refund|credit|compensation|goodwill|invoice|payment"),
    ("broken", r"broken|not work|does not|doesn't|machine|oven|fridge|dishwasher|appliance|tv|light|repair|leak"),
]
_PATH_TOPIC = {"access_lockout": "access", "cleanliness_housekeeping": "cleaning", "utilities_maintenance": "broken",
               "noise_neighbor_dispute": "noise", "safety_emergency": "danger", "billing_refund_relocation": "money",
               "general_inquiry": "question"}


def guest_topic(ticket: dict[str, Any]) -> str:
    """The case's topic key (GUEST_CASE_TITLE): from what was booked, then Arbio's title words, then the category."""
    kinds = {e.get("event_type") for e in ticket.get("events", [])}
    title = str(ticket.get("title") or "").lower()
    if "stay_change" in kinds:
        return "stay"
    if "service_booked" in kinds and "towel" in title:
        return "towels"
    for key, rx in _TOPIC_WORDS:
        if re.search(rx, title):
            return key
    if "service_booked" in kinds:
        return "cleaning"
    return _PATH_TOPIC.get(str(ticket.get("resolution_path") or ticket.get("category") or ""), "request")


def guest_case(ticket: dict[str, Any], language: str | None = "en") -> dict[str, Any]:
    """One case as the guest's "My requests" view shows it: title in the guest's language, status, steps, timeline."""
    code = guest_lang(language)
    events = ticket.get("events", [])
    timeline = guest_timeline(events, code)
    title = GUEST_CASE_TITLE[code][guest_topic(ticket)]
    return {"id": ticket.get("id"), "title": title, "status": ticket.get("status"), "updated_at": ticket.get("updated_at"),
            "created_at": ticket.get("created_at"), "human": bool(ticket.get("escalated_to_human")),
            "steps": [{"team": s["team"], "task": _step_text(s, code), "due": s["due"]} for s in guest_steps(events, code)],
            "timeline": timeline}
