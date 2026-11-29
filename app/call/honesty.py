"""Claims bound to tool results: the claim patterns, which tools make which claim true, and the check after
every reply (an unbacked "done" is corrected, a promised time without a task gets one)."""

from __future__ import annotations

import asyncio
import logging
import re
import time

from app import security
from app.process import promises
from app.call.text import telemetry_text

log = logging.getLogger("arbio.live")


# A sentence that says an action IS done ("I've booked...", "ist gebucht", "wysłałam..."). Such a sentence is held until
# a tool of this conversation backs it, so the guest never hears a claim that the tool result may contradict.
CLAIM_RE = re.compile(
    r"\bI(?:'ve| have|'m| am)?\s+(?:just\s+|now\s+|already\s+|also\s+)*(?:booked|reserved|scheduled|arranged|sent|resent|"
    r"dispatched|ordered|organi[sz]ed|organi[sz]ing|cancell?ed|applied|credited|refunded|reset|unlocked|opened|"
    r"(?:re)?booking|sending|dispatching|arranging|informed|notified|contacted|alerted|passed|forwarded|requested)\b|"
    r"\b(?:is|are|has been|have been)\s+(?:now\s+|already\s+|just\s+)?(?:booked|reserved|scheduled|arranged|"
    r"dispatched|on (?:its|their|the) way|cancell?ed|applied|refunded|credited|reset)\b|"
    r"\b(?:habe|hab|haben)\b[^.!?]{0,60}\b(?:gebucht|reserviert|geschickt|gesendet|storniert|organisiert|veranlasst|"
    r"beauftragt|informiert|zurückgesetzt|geöffnet|gutgeschrieben|erstattet|bestellt)\b|"
    r"\b(?:ist|sind|wurde|wurden)\s+(?:jetzt\s+|schon\s+|bereits\s+)?(?:gebucht|reserviert|unterwegs|storniert|"
    r"gutgeschrieben|beauftragt)\b|"
    r"\b(?:zarezerwował|wysłał|zamówił|anulował|zorganizował|przesłał|zgłosił|otworzył|zresetował|przekazał|"
    r"poinformował|umówił|wezwał|poprosił)(?:am|em|yśmy|iśmy)\b|"
    r"\b(?:jest|są|został[aoy]?|zostały)\s+(?:już\s+)?(?:zarezerwowan|umówion|wysłan|anulowan|w drodze)\w*|"
    r"\bj'ai\s+(?:déjà\s+)?(?:réservé|envoyé|annulé|organisé|programmé|commandé|informé|réinitialisé|ouvert|appliqué|"
    r"crédité|prévenu)\b|"
    r"\bhe\s+(?:ya\s+)?(?:reservado|enviado|cancelado|organizado|programado|pedido|informado|abierto|aplicado)\b|"
    r"\bho\s+(?:già\s+)?(?:prenotato|inviato|annullato|organizzato|programmato|ordinato|informato|aperto|applicato)\b",
    re.I)
# What a claim is about -> the tools that make it true ("run_flat_action:<action>" for flat actions).
CLAIM_TOOLS = {
    "visit": (re.compile(r"book|reserv|schedul|dispatch|technic|clean|visit|repair|plumb|gebucht|techniker|reinigung|"
                         r"zarezerw|umówi|technik|sprząt|wezwa|réserv|technicien|reservad|técnico|prenotat|tecnico", re.I),
              {"run_flat_action:dispatch_maintenance", "run_flat_action:dispatch_housekeeping", "book_service",
               "book_stay_change"}),
    "access": (re.compile(r"code|unlock|door|sms|instruction|tür|türcode|kod|drzwi|porte|puerta|porta|codice|código", re.I),
               {"run_flat_action:reset_smart_lock_pin", "run_flat_action:remote_unlock_door", "send_access_instructions"}),
    "money": (re.compile(r"credit|refund|goodwill|gutschrift|erstatt|zwrot|rabat|rembours|crédit|reembolso|rimborso", re.I),
              {"run_flat_action:apply_goodwill_credit"}),
    "cancel": (re.compile(r"cancel|storn|anul|annul", re.I), {"cancel_service", "close_cases"}),
    "team": (re.compile(r"inform|notif|contact|alert|team|colleague|pass|forward|request|kolleg|zespoł|zespół|przekaza|"
                        r"zgłosi|collègue|équipe|equipo|squadra", re.I),
             {"assign_team_task", "contact", "transfer_to_human", "create_or_update_ticket"}),
}
ACTION_TOOLS = set().union(*(tools for _, tools in CLAIM_TOOLS.values()))


class HonestyMixin:
    """CallSession methods run after each of Mia's replies."""

    # ---------- after every reply: memory, honesty, schedule truth ----------

    async def after_agent_turn(self, text: str) -> None:
        try:
            self.save_memory()   # every turn: an abrupt hang-up never loses the conversation
        except Exception as exc:
            security.log_exception("save_memory", exc)
        try:
            await self.check_reply(text)
        except Exception as exc:
            security.log_exception("check_reply", exc)

    TIME_RE = re.compile(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\b")
    ANNOUNCE_ONLY_RE = re.compile(
        r"^\W*(\w+\W+){0,3}(one moment|just a moment|a moment|let me (just )?(check|see|look|find|contact|ask)|"
        r"i('ll| will) (now |just )?(check|contact|ask|look|find|get|call)|einen moment|chwileczk|un (petit )?(instant|moment)|"
        r"un momento|un attimo)", re.I)

    UNBACKED_DONE_Q = ("Does the agent's reply say that something IS ALREADY DONE (booked, entered, arranged, reserved, "
                       "cancelled, sent, refunded, credited, approved, contacted, called, dispatched, closed) for which "
                       "none of the listed successful tool calls did exactly that? Each claim needs its own tool: a "
                       "credit does not book a stay change, and check_ tools only check. Saying what is being checked, "
                       "offering, or asking does not count.")

    def honesty_context(self, text: str) -> str:
        tools = "; ".join(self.done_log[-12:]) or "none"   # "it is booked" may refer to an earlier turn's booking
        return (f"AGENT REPLY TO THE GUEST: {text}\n\nSUCCESSFUL TOOL CALLS IN THIS CONVERSATION (oldest first, name and "
                f"result): {tools}\n"
                "(book_service / book_stay_change results also mean the payment link was sent; send_access_instructions "
                "means the instructions were sent; assign_team_task means the team was informed.)"
                + (f"\nBACK OFFICE UPDATES the agent was given to pass on (true, done by the team; relaying them is "
                   f"backed): {' | '.join(self.backoffice_log[-4:])}" if self.backoffice_log else ""))

    async def check_reply(self, text: str) -> None:
        """A false fact in Mia's reply is corrected right after it, as a short continuation. If the guest has spoken
        since, the correction becomes guidance for the next reply instead (never a second answer on top)."""
        if not self.booking or self.handoff_at:
            return
        turn = self.caller_turns
        # 0) Only announced, nothing done ("One moment while I contact the team") and no tool follows: do it now.
        if len(text.split()) <= 20 and self.ANNOUNCE_ONLY_RE.search(text) and not re.search(r"\d", text):
            await asyncio.sleep(1.5)
            if not self.tools_running and time.monotonic() - self.last_tool_call_at > 3 and self.caller_turns == turn:
                await self.note(speak_now=True, kind="correction", text=(
                    "You only said what you would do. Do it now with your tools, then tell the guest the result and the time "
                    "in one short sentence."))
                return
        # 1) A time from before a schedule change (the guest was moved): correct it at once, in code.
        mine = self.tickets.schedule.guest_bookings(self.booking_code) if self.booking_code.startswith("rsv-") else []
        said = {f"{int(h):02d}:{m}" for h, m in self.TIME_RE.findall(text)}
        for b in mine:
            cur = b["slot"][-5:]
            old = (b.get("moved_from") or "")
            mo = re.search(r"(\d{2}:\d{2})", old)
            if mo and mo.group(1) in said and cur not in said:
                await self.note(speak_now=self.caller_turns == turn, kind="correction", text=(
                    f"Correction needed: the {b['title'].lower()} was moved and is now {b['slot']}-{b['until']} with "
                    f"{b['who']}, not {mo.group(1)}. Tell the guest the current time in one short sentence."))
                return
        # 2) The promise ledger (app/process/promises.py): every unbacked claim or promise ends in an action, a task
        # or a correction, once. If it settled something, that is the answer to this reply.
        if await self.reconcile_promises(text, turn):
            return
        # 3) Claims and promises the tools of this turn do not back (Decision 1 reads every reply and the tool list: a
        # word list misses "Gutschrift angewendet" and every language it was not written for).
        has_task = any(x in ("assign_team_task", "book_service", "book_stay_change", "contact", "cancel_service")
                       or x.startswith("run_flat_action") for x in self.turn_tools_ok)
        r = await self.engine.ask(self.honesty_context(text), {
             "unbacked_done": self.UNBACKED_DONE_Q,
             "time_promise": "Does the agent's reply promise the guest that something will happen or that they will hear "
                             "back by a specific time or within a time span (e.g. 'by 14:00', 'within 2 hours', 'someone "
                             "will call you at 11')?"})
        if r.get("unbacked_done", 0) >= 0.8:
            log.info("unbacked claim on %s: %s", self.call_id, telemetry_text(text[:160], self.booking))
            await self.flag_honesty(turn)
        elif r.get("time_promise", 0) >= 0.7 and not has_task and not self.open_task_exists():
            m = self.TIME_RE.search(text)
            due = f"today {int(m.group(1)):02d}:{m.group(2)}" if m else "within 2 h"
            tid = await self.case(f"Guest request · {self.booking.get('flat_name', '')}", self.last_path or "general_inquiry")
            await self.tickets.add_task(tid, team="guest_communication", due=due, actor="Arbio honesty check",
                                        task=f"Mia promised the guest: \"{text[:220]}\". Make sure it happens and tell the guest.")
            await self.send("ticket", ticket=self.tickets.get_ticket(tid))

    def ledger_log(self) -> str:
        """What really happened for this guest: this call's successful tools, the case's tasks, the staff bookings and
        the back office updates Mia passed on."""
        t = self.tickets.get_ticket(self.ticket_id) if self.ticket_id else None
        tasks = [f"TASK {e['metadata'].get('team')} due {e['metadata'].get('due')}: {str(e['metadata'].get('task'))[:100]}"
                 for e in (t or {}).get("events", []) if e["event_type"] == "task"]
        visits = self.tickets.schedule.guest_bookings(self.booking_code) if self.booking_code.startswith("rsv-") else []
        return " | ".join([*self.done_log[-12:], *tasks[-8:], *(f"STAFF {v['title']} {v['slot']}" for v in visits),
                           *(f"BACK OFFICE {b}" for b in self.backoffice_log[-4:])])

    def promise_channel(self, turn: int) -> promises.Channel:
        async def ticket_id() -> str:
            return await self.case(f"Guest request · {self.booking.get('flat_name', '')}", self.last_path or "general_inquiry")

        async def correct(text: str) -> None:
            # The next-turn guidance channel: a short continuation only once the reply ended and the guest is quiet.
            await self.note(speak_now=self.caller_turns == turn and not self.agent_speaking, kind="correction", text=(
                f"Correct yourself to the guest in ONE short natural sentence, in their language: {text}"))

        async def telemetry(payload: dict) -> None:
            await self.telemetry("promise", **payload)
            await self.send("promise", **payload)

        return promises.Channel(self.booking_code, ticket_id, self.run_tool, correct, telemetry)

    async def reconcile_promises(self, text: str, turn: int) -> bool:
        if not getattr(self, "promises", None):
            return False
        items = await self.promises.check(self.promise_channel(turn), text, self.ledger_log(), bool(CLAIM_RE.search(text)))
        if items:
            self._honesty_turn = turn
        return bool(items)

    async def sweep_promises(self) -> None:
        """Call end: a promise whose reconciliation did not finish becomes a Guest Communication task."""
        if not (getattr(self, "promises", None) and self.booking and self.ticket_id):
            return
        try:
            await self.promises.sweep(self.promise_channel(self.caller_turns))
        except Exception as exc:
            security.log_exception("promise sweep", exc)

    def open_task_exists(self) -> bool:
        t = self.tickets.get_ticket(self.ticket_id) if self.ticket_id else None
        return any(e["event_type"] == "task" and not (e["metadata"] or {}).get("done") for e in (t or {}).get("events", []))

    async def flag_honesty(self, turn: int) -> None:
        if getattr(self, "_honesty_turn", -1) == turn:
            return
        self._honesty_turn = turn
        await self.note(speak_now=self.caller_turns == turn, kind="correction", text=(
            "Your last reply said something was already done, but no tool did it. If the guest agreed, do it now with the "
            "tool and confirm; otherwise correct it in one short sentence (say what you will do and when). Never claim "
            "an action without the tool."))
