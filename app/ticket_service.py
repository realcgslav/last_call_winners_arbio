"""Live Arbio Ticket System, Booking Lookup, Operational Actions, and Real-Time Event Hub."""

from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
from datetime import datetime
import unicodedata
from pathlib import Path
from typing import Any

from app.database import get_connection, init_db, utc_now_iso
from app.playbooks import get_playbook


def _norm_name(name: str) -> str:
    """'Zieliński, Anna' and 'anna zielinski' compare equal."""
    plain = unicodedata.normalize("NFKD", (name or "").casefold().translate(str.maketrans("łøđ", "lod")))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return " ".join(sorted(re.findall(r"\w+", plain)))


def _digits(phone: str) -> str:
    return re.sub(r"\D", "", phone or "")


def _norm_id(code: str) -> str:
    """Reservation ids as people say them: without 'rsv', dashes or spaces."""
    return re.sub(r"[^a-z0-9]", "", (code or "").casefold()).removeprefix("rsv")


class OpsEventHub:
    """In-process pub/sub hub broadcasting live ticket, decision, and call updates to ops clients.

    Every subscriber queue is bounded. A subscriber that falls behind is dropped (its socket notices via active())."""

    def __init__(self, max_subscribers: int = 64) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.max_subscribers = max_subscribers

    def subscribe(self, maxsize: int = 200) -> asyncio.Queue[dict[str, Any]]:
        if len(self._subscribers) >= self.max_subscribers:
            raise RuntimeError("too many event subscribers")
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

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


VALID_STATUSES = {"open", "in_progress", "waiting_team", "escalated_human", "resolved"}
VALID_PRIORITIES = ("P0_critical", "P1_urgent", "P2_high", "P3_normal")


class TicketSystem:
    """SQLite-backed live ticket, booking, and operational action manager."""

    def __init__(self, db_path: Path, event_hub: OpsEventHub, ai_credit_limit_eur: int = 75) -> None:
        self.db_path = db_path
        self.event_hub = event_hub
        self.ai_credit_limit_eur = ai_credit_limit_eur
        init_db(db_path)
        from app.security import register_codes
        with self._conn() as conn:
            register_codes(r["smart_lock_pin"] for r in conn.execute("SELECT smart_lock_pin FROM bookings"))
        from app.scheduler import StaffScheduler
        self.schedule = StaffScheduler(self)   # every staff-consuming action goes through here

    def _conn(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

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

    def list_tickets(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tickets WHERE status = ? ORDER BY updated_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tickets ORDER BY escalated_to_human DESC, updated_at DESC"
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

    def _next_ticket_id(self, conn: sqlite3.Connection) -> str:
        row = conn.execute("SELECT id FROM tickets ORDER BY id DESC LIMIT 1").fetchone()
        if not row:
            return "TKT-1050"
        try:
            num = int(str(row["id"]).split("-")[1])
            return f"TKT-{num + 1}"
        except (IndexError, ValueError):
            return f"TKT-{random.randint(2000, 9999)}"

    async def create_or_update_ticket(
        self,
        *,
        booking_code: str,
        title: str,
        description: str,
        resolution_path: str = "general_inquiry",
        priority: str | None = None,
        status: str = "open",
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
            status = "open"
        title, description = (title or "Guest case")[:200], (description or "")[:4000]

        eff_priority = priority or playbook.default_priority
        now = utc_now_iso()

        with self._conn() as conn:
            existing = None
            if ticket_id:
                existing = conn.execute(
                    "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
                ).fetchone()

            if existing:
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
                        playbook.sla_minutes,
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
                        playbook.sla_minutes,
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
        assert ticket is not None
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
        now = utc_now_iso()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if not row:
                return None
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
    ) -> dict[str, Any]:
        booking = self.lookup_booking(booking_code)
        if not booking or booking["booking_code"] == "UNVERIFIED-CALLER":
            return {"ok": False, "error": "Booking not found or caller not verified."}
        booking_code = booking["booking_code"]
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
                return {"ok": False, "requires_human_escalation": True, "error": (
                    "Too many code resets / remote unlocks for this booking in the last hour. A colleague must check it.")}

        now = utc_now_iso()
        result: dict[str, Any]

        if action in ("reset_smart_lock_pin", "remote_unlock_door") and booking["smart_lock_id"] == "none":
            return {
                "ok": False,
                "requires_human_escalation": False,
                "error": (
                    f"{booking['flat_name']} has no smart lock ({booking['smart_lock_model']}). "
                    "Walk the guest through the key box steps, or open a ticket for Property Management."
                ),
            }

        if action == "reset_smart_lock_pin":
            if "offline" in booking["smart_lock_status"].lower():
                return {
                    "ok": False,
                    "requires_human_escalation": True,
                    "error": (
                        f"Smart lock {booking['smart_lock_id']} is currently reporting "
                        f"'{booking['smart_lock_status']}' and cannot sync a new PIN remotely. "
                        "Escalate to Human Field Ops / Emergency Locksmith immediately."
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
                    "requires_human_escalation": True,
                    "error": (
                        f"Remote unlock failed: {booking['smart_lock_id']} reports '{booking['smart_lock_status']}'. "
                        "Escalate to Human Field Ops immediately."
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
            # Free fixes of Arbio's fault: booked on the shared staff schedule with a concrete person and slot.
            from app.scheduler import Request
            d = (details or "").lower()
            from app.scheduler import detect_skill
            cleaning_words = re.search(r"clean|dirty|schmutz|putz|stain|smell|towel|linen|handt|bettw|sheet|mould|mold|schimmel|"
                                       r"dust|hair|trash|müll|nettoy|ménage|limpi|sprząt", d)
            if action == "dispatch_maintenance" or (detect_skill(d) != "general" and not cleaning_words):
                job = "repair"   # a battery, a lock or a radiator is a technician's job, whatever the model picked
            elif re.search(r"towel|linen|handt|bettw|sheet", d) and not re.search(r"clean|dirty|schmutz|putz|stain|smell", d):
                job = "linen_drop"
            else:
                job = "housekeeping"
            case = self.get_ticket(ticket_id) if ticket_id else None
            sched = await self.schedule.book(Request(
                booking_code=booking_code, job=job, ticket_id=ticket_id, paid=False,
                case_priority=case_priority or (case or {}).get("priority") or "P2_high", details=details or ""))
            if not sched.get("ok"):
                team = "cleaning partner" if job != "repair" else "Property Management"
                result = {"ok": True, "action": action, "status": "requested", "schedule": sched,
                          "message": (f"No free person on the staff schedule for {booking['flat_name']} before check-out. "
                                      f"Request sent to the {team}; they confirm a time. Do not promise an exact time.")}
            else:
                what = "Cleaning" if job != "repair" else "Repair visit"
                surcharge = (" Weekend emergency call-out: a surcharge applies (Arbio pays)."
                             if job == "repair" and datetime.fromisoformat(sched["slot_iso"]).weekday() >= 5
                             and sched.get("resource_kind") == "technician" else "")
                result = {"ok": True, "action": action, "status": "booked", "slot": sched["slot"], "until": sched["until"],
                          "who": sched["who"], "priority": sched["priority"], "case": ticket_id,
                          "message": (f"{what} booked for {booking['flat_name']} ({details or 'refresh, linen and towels'}): "
                                      f"{sched['who']}, {sched['slot']}-{sched['until']}. Free for the guest (Arbio's fault). "
                                      f"Tell the guest this exact time and who comes.{surcharge}")}
                for k in ("priority_decision", "without_priority_it_would_have_been"):
                    if k in sched:
                        result[k] = sched[k]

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
            locks = self.__dict__.setdefault("_credit_locks", {})
            async with locks.setdefault(booking_code, asyncio.Lock()):
                if not ticket_id or not (self.get_ticket(ticket_id) or {}).get("booking_code") == booking_code:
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
        target_queue: str = "Senior Guest Relations",
        priority: str = "P1_urgent",
        resolution_path: str = "billing_refund_relocation",
    ) -> dict[str, Any]:
        if not ticket_id:
            created = await self.create_or_update_ticket(
                booking_code=booking_code,
                title=f"Escalated: {reason[:64]}",
                description=handoff_summary,
                resolution_path=resolution_path,
                priority=priority,
                status="escalated_human",
                assigned_agent=f"Queue: {target_queue}",
            )
            ticket_id = created["id"]

        from app.security import redact_codes
        handoff_summary = redact_codes(handoff_summary or "")[:6000]
        reason = (reason or "")[:300]
        now = utc_now_iso()
        human_agent = (
            "Elena Vogt (Emergency Duty Lead)"
            if target_queue == "Emergency Duty Desk" or priority == "P0_critical"
            else "Marcus Weber (Senior Guest Relations)"
        )
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE tickets
                SET status = 'escalated_human',
                    priority = ?,
                    assigned_team = ?,
                    assigned_agent = ?,
                    escalated_to_human = 1,
                    escalation_reason = ?,
                    handoff_summary = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    priority,
                    target_queue,
                    human_agent,
                    reason,
                    handoff_summary,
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
                    "Gemini Decision 1 / Voice Agent",
                    "escalated_to_human",
                    f"Warm-transferred to {human_agent} ({target_queue}). Reason: {reason}",
                    json.dumps(
                        {
                            "target_queue": target_queue,
                            "human_agent": human_agent,
                            "reason": reason,
                        }
                    ),
                    now,
                ),
            )
            conn.commit()

        ticket = self.get_ticket(ticket_id)
        assert ticket is not None
        await self.event_hub.publish("ticket.escalated", ticket)
        return ticket

    # ---------- Live call helpers ----------

    PRIORITY_RANK = {"P3_normal": 0, "P2_high": 1, "P1_urgent": 2, "P0_critical": 3}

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
            conn.execute("UPDATE tickets SET priority = ? WHERE id = ?", (priority, ticket_id))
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
        locks = self.__dict__.setdefault("_task_locks", {})
        async with locks.setdefault(ticket_id, asyncio.Lock()):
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
        await self.event_hub.publish("message.new", msg)
        return msg

    def messages(self, booking_code: str, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM guest_messages WHERE booking_code = ? ORDER BY id DESC LIMIT ?",
                                (booking_code, limit)).fetchall()
        return [dict(r) for r in reversed(rows)]

    async def ensure_case(self, booking_code: str, **create: Any) -> str:
        """The guest's open case, created once. Everything (call, chat, back office, replay) goes through here,
        under a per-guest lock, so one problem never ends up in two cases."""
        locks = self.__dict__.setdefault("_case_locks", {})
        lock = locks.setdefault(booking_code, asyncio.Lock())
        async with lock:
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
                "WHERE booking_code = ? ORDER BY started_at DESC LIMIT ?", (booking_code, limit)).fetchall()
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
        limit = max(1, min(int(limit), 500))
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
