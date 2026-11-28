"""Live Arbio Ticket System, Booking Lookup, Operational Actions, and Real-Time Event Hub."""

from __future__ import annotations

import asyncio
import difflib
import json
import random
import re
import sqlite3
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
    """In-process pub/sub hub broadcasting live ticket, decision, and call updates to ops clients."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self, maxsize: int = 200) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(queue)

    async def publish(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {
            "type": event_type,
            "timestamp": utc_now_iso(),
            "payload": payload,
        }
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                stale.append(q)
        for q in stale:
            self._subscribers.discard(q)


class TicketSystem:
    """SQLite-backed live ticket, booking, and operational action manager."""

    def __init__(self, db_path: Path, event_hub: OpsEventHub, ai_credit_limit_eur: int = 75) -> None:
        self.db_path = db_path
        self.event_hub = event_hub
        self.ai_credit_limit_eur = ai_credit_limit_eur
        init_db(db_path)

    def _conn(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

    # ---------- Bookings ----------

    def list_bookings(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM bookings ORDER BY booking_code").fetchall()
            return [dict(r) for r in rows]

    def verify_caller(self, *, full_name: str, phone: str = "", email: str = "",
                      reservation_id: str = "") -> dict[str, Any] | None:
        """The booking of a caller who gave the full name AND a matching phone number, email or reservation id.
        Names and flats can be guessed, so a name alone never identifies anyone."""
        name, digits, mail, rid = _norm_name(full_name), _digits(phone), email.strip().casefold(), _norm_id(reservation_id)
        if len(name.split()) < 2:
            return None
        matches = []
        for b in self.list_bookings():
            if b["booking_code"] == "UNVERIFIED-CALLER":
                continue
            own_digits, own_mail = _digits(b["guest_phone"]), b["guest_email"].strip().casefold()
            second = (
                (len(digits) >= 9 and len(own_digits) >= 9 and digits[-9:] == own_digits[-9:])
                or (len(mail) >= 5 and mail == own_mail)
                or (len(rid) >= 8 and rid == _norm_id(b["booking_code"])))
            # Speech recognition may misspell a name a little; the second detail must match exactly.
            if second and difflib.SequenceMatcher(None, name, _norm_name(b["guest_name"])).ratio() >= 0.85:
                matches.append(b)
        if not matches:
            return None
        today = "2026-11-28"   # the data pack's day
        current = [b for b in matches if b["check_in"][:10] <= today <= b["check_out"][:10]]
        upcoming = sorted((b for b in matches if b["check_in"][:10] > today), key=lambda b: b["check_in"])
        past = sorted(matches, key=lambda b: b["check_out"], reverse=True)
        return self.lookup_booking((current or upcoming or past)[0]["booking_code"])

    def lookup_booking(self, booking_code: str) -> dict[str, Any] | None:
        """Exact booking code only. Callers are identified with verify_caller."""
        q = (booking_code or "").strip()
        if not q:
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
            # Never another guest's booking: unknown callers get the placeholder.
            booking_code = "UNVERIFIED-CALLER"
            booking = self.lookup_booking(booking_code)
            if not booking:
                raise ValueError("Unknown booking")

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
    ) -> dict[str, Any]:
        booking = self.lookup_booking(booking_code)
        if not booking:
            return {"ok": False, "error": f"Booking '{booking_code}' not found."}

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
            new_pin = f"{random.randint(100000, 999999)}"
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
            requested = int(amount_eur or 0)
            if requested <= 0:
                return {"ok": False, "error": "Specify a positive amount_eur for goodwill credit."}
            if requested > self.ai_credit_limit_eur:
                return {
                    "ok": False,
                    "requires_team_approval": "guest_experience",
                    "error": (
                        f"EUR {requested} is above your limit of EUR {self.ai_credit_limit_eur}. Do not promise it. "
                        "Create an assign_team_task for guest_experience with the request and tell the guest when they will hear back."
                    ),
                }
            if ticket_id:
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
        """A piece of work a team owes on this case, with a due time. Shown on the board as an open task."""
        from app.sim_clock import clock
        return await self.add_event(
            ticket_id, actor=actor, event_type="task",
            message=f"TASK for {team} (due {due}): {task}",
            metadata={"team": team, "task": task, "due": due, "done": False, "created_sim": clock.now().isoformat()},
        )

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
            conn.commit()
        await self.event_hub.publish("tickets.cleared", {"deleted": n})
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
