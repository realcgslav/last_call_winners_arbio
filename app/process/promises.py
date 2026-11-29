"""The promise ledger: nothing Mia says she did or will do gets lost (rule 4: done only when the guest was told the
truth about it).

After every finished reply (never on the voice path: it runs after the reply, as a task) and for every message the
case worker sends:
  1  Decision 1 reads the reply and the log of what really happened (successful tools, tasks, staff bookings) and
     answers two closed questions: a done-claim, or a promise, that the log does not back?
  2  only then the quick case-worker model turns the reply into precise commitments (what, for whom, by when) and a
     plan for each: `action` (a normal tool of the channel, with all its gates), `task` (a team task with the
     guest's words and a due time from the SLA rules) or `correct` (one short natural sentence to the guest)
  3  every commitment ends in exactly one outcome: kept (the action ran), reconciled (a task), corrected (Mia
     corrects herself). A refused action becomes a correction; any failure becomes a Guest Communication task
     (fail safe). The same promise is reconciled once per booking (ledger key), never twice.
Each step is a case event (promise_recorded / promise_kept / promise_reconciled / promise_corrected) and a telemetry
event ("promise") for the /tech graph. The guest's "My requests" view shows only the resulting team step.
The reconciler has no powers of its own: it calls the channel's own `run_tool`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any
from collections.abc import Awaitable, Callable

from app import security
from app.process import sla
from app.sim_clock import clock

log = logging.getLogger("arbio.promises")

UNBACKED_CLAIM_Q = ("Does the agent's reply say that something IS ALREADY DONE (sent, booked, arranged, informed, "
                    "called, refunded, credited, opened, cancelled) for which the log below shows nothing that did it?")
UNBACKED_PROMISE_Q = ("Does the agent's reply promise that someone WILL do something for the guest (call back, come, "
                      "send, check, arrange, by a time or later) that no task, booking or tool in the log below covers?")
THRESHOLD = 0.75
RECONCILER_MODEL = os.getenv("ARBIO_MODEL_QUICK", "gemini-4-hydrogen")   # the case worker's quick model
DECIDE_S, EXTRACT_S = 6.0, 12.0
# What the reconciler may ask the channel to do (all through the channel's normal gates).
RECONCILE_TOOLS = {"assign_team_task", "send_access_instructions", "run_flat_action", "contact", "create_or_update_ticket"}
TEAMS = ("guest_communication", "property_management", "cleaning_partner", "guest_experience", "central_ops", "finops")

EXTRACT_PROMPT = """You check one reply of Mia, Arbio's guest support agent, against what really happened.
REPLY: {reply}
LOG OF WHAT REALLY HAPPENED (tools, tasks, bookings): {log}
List every commitment in the reply that the log does NOT back: a claim that something is done, or a promise that
something will happen. For each, choose ONE plan:
- "action": it can be done now with one tool: {tools} (give tool and args exactly as the tool takes them; for
  run_flat_action give {{"action": ..., "details": ...}}); only when the guest asked for it.
- "task": a team must do it: give team (one of {teams}) and a due time like "today 16:00" or "within 2 h".
- "correct": it must not or cannot be done (money above the rules, an invented fact, a promise about another
  guest): give the correction Mia says, ONE short natural sentence in the reply's language.
Always give "correction" too (used if the action is refused). Return JSON: {{"items": [{{"what": "...", "for_whom":
"...", "by_when": "...", "plan": "action|task|correct", "tool": "...", "args": {{}}, "team": "...", "due": "...",
"correction": "..."}}]}}"""


@dataclass
class Channel:
    """How the ledger acts on one channel: the channel's own gated tools, how Mia corrects herself, telemetry."""
    booking_code: str
    ticket_id: Callable[[], Awaitable[str]]
    run_tool: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
    correct: Callable[[str], Awaitable[None]]
    telemetry: Callable[[dict[str, Any]], Awaitable[None]]
    tools: frozenset[str] = frozenset(RECONCILE_TOOLS)   # the reconcile tools this channel has
    actor: str = "Arbio promise ledger"


def _key(booking_code: str, what: str) -> str:
    norm = re.sub(r"\W+", " ", (what or "").lower()).strip()[:120]
    return hashlib.sha256(f"{booking_code}|{norm}".encode()).hexdigest()[:16]


class PromiseLedger:
    def __init__(self, tickets: Any, engine: Any, generate: Callable[[str], Awaitable[str]] | None) -> None:
        self.tickets, self.engine, self.generate = tickets, engine, generate

    async def unbacked(self, reply: str, log_text: str) -> tuple[float, float]:
        """Decision 1: (P(unbacked done-claim), P(unbacked promise)). Raises on failure (the caller fails safe)."""
        ctx = f"AGENT REPLY TO THE GUEST: {reply}\n\nLOG: {log_text or 'nothing'}"
        r = await asyncio.wait_for(self.engine.ask(ctx, {"claim": UNBACKED_CLAIM_Q, "promise": UNBACKED_PROMISE_Q}), DECIDE_S)
        return float(r.get("claim", 0) or 0), float(r.get("promise", 0) or 0)

    async def extract(self, reply: str, log_text: str) -> list[dict[str, Any]]:
        if not self.generate:
            raise RuntimeError("no reconciler model")
        raw = await asyncio.wait_for(self.generate(EXTRACT_PROMPT.format(
            reply=reply[:1500], log=log_text[:3000] or "nothing", tools=", ".join(sorted(RECONCILE_TOOLS)),
            teams=", ".join(TEAMS))), EXTRACT_S)
        items = json.loads(raw).get("items") or []
        return [i for i in items if isinstance(i, dict) and i.get("what")][:4]

    async def check(self, ch: Channel, reply: str, log_text: str, suspicious: bool = False) -> list[dict[str, Any]]:
        """The whole reconciliation of one reply; never raises (a call or a worker run must not break).
        suspicious: the channel's own claim pattern matched; without a Decision 1 verdict that alone is a task."""
        try:
            p_claim, p_promise = await self.unbacked(reply, log_text)
        except Exception as exc:
            security.log_exception("promise check (Decision 1)", exc)
            p_claim, p_promise = (1.0, 0.0) if suspicious else (0.0, 0.0)
            if suspicious:
                return [await self.settle(ch, {"what": reply[:200], "plan": "task", "team": "guest_communication"}, reply)]
        if max(p_claim, p_promise) < THRESHOLD:
            if suspicious:   # a claim pattern the log backs: visible as checked, nothing to do
                await ch.telemetry({"status": "backed", "what": reply[:120], "outcome": "the log backs it"})
            return []
        try:
            items = await self.extract(reply, log_text)
        except Exception as exc:
            security.log_exception("promise extraction", exc)
            items = [{"what": reply[:200], "for_whom": "the guest", "by_when": "", "plan": "task", "team": "guest_communication"}]
        out = []
        for item in items or [{"what": reply[:200], "plan": "task", "team": "guest_communication"}]:
            out.append(await self.settle(ch, item, reply))
        return [o for o in out if o]

    async def settle(self, ch: Channel, item: dict[str, Any], reply: str) -> dict[str, Any] | None:
        key = _key(ch.booking_code, item["what"])
        if any(r["data"].get("key") == key for r in self.tickets.records.find("promise", ch.booking_code)):
            return None   # this promise was reconciled before: never twice
        tid = await ch.ticket_id()
        rec = self.tickets.records.add("promise", ch.booking_code, ticket_id=tid, status="recorded",
                                       data={"key": key, "what": item["what"][:200], "for_whom": item.get("for_whom"),
                                             "by_when": item.get("by_when"), "plan": item.get("plan"), "reply": reply[:300]})
        await self._event(ch, tid, "promise_recorded", f"Promise recorded: {item['what'][:160]}")
        try:
            status, detail = await self._carry_out(ch, tid, item)
        except Exception as exc:
            security.log_exception("promise settle", exc)
            status, detail = await self._task(ch, tid, item, "guest_communication")
        self.tickets.records.update(rec["id"], status=status, outcome=detail[:200])
        await self._event(ch, tid, f"promise_{status}", f"Promise {status}: {item['what'][:120]} -> {detail[:160]}")
        await ch.telemetry({"status": status, "what": item["what"][:120], "outcome": detail[:120]})
        return {"what": item["what"], "status": status, "detail": detail}

    async def _carry_out(self, ch: Channel, tid: str, item: dict[str, Any]) -> tuple[str, str]:
        plan = item.get("plan")
        if plan == "action" and item.get("tool") not in ch.tools:
            plan = "task"   # this channel has no such tool: a team does it
        if plan == "action":
            res = await ch.run_tool(item["tool"], dict(item.get("args") or {}))
            if res.get("ok", True) and not res.get("error"):
                return "kept", f"{item['tool']} done"
            plan = "correct"   # the channel's gates refused it: Mia must not have promised it
        if plan == "correct":
            text = (item.get("correction") or "").strip() or "Let me correct that: a colleague checks it and gets back to you."
            await ch.correct(text[:300])
            return "corrected", text
        team = item.get("team") if item.get("team") in TEAMS else "guest_communication"
        return await self._task(ch, tid, item, team)

    async def _task(self, ch: Channel, tid: str, item: dict[str, Any], team: str) -> tuple[str, str]:
        ticket = self.tickets.get_ticket(tid) or {}
        due = (item.get("due") or "").strip()[:40] or sla.task_due(team, ticket.get("priority"), clock.now())
        await self.tickets.add_task(tid, team=team, due=due, actor=ch.actor,
                                    task=f"Mia told the guest: \"{item['what'][:200]}\""
                                         + (f" (by {item['by_when']})" if item.get("by_when") else "") + ". Make it happen.")
        return "reconciled", f"task for {team}, due {due}"

    async def sweep(self, ch: Channel) -> int:
        """End of a call: a commitment still only recorded (its reconciliation was cut off) becomes a task."""
        n = 0
        for r in self.tickets.records.find("promise", ch.booking_code, status="recorded"):
            await self._task(ch, r["ticket_id"], r["data"], "guest_communication")
            self.tickets.records.update(r["id"], status="reconciled", outcome="end of call: task for guest_communication")
            n += 1
        return n

    async def _event(self, ch: Channel, tid: str, kind: str, message: str) -> None:
        await self.tickets.add_event(tid, actor=ch.actor, event_type=kind, message=message[:400])


def gemini_generate(api_key: str, model: str = RECONCILER_MODEL) -> Callable[[str], Awaitable[str]]:
    """The reconciler model (the case worker's quick model), JSON out. Created lazily: no network at import."""
    holder: dict[str, Any] = {}

    async def generate(prompt: str) -> str:
        from google import genai
        from google.genai import types
        client = holder.setdefault("c", genai.Client(api_key=api_key))
        resp = await client.aio.models.generate_content(
            model=model, contents=prompt, config=types.GenerateContentConfig(response_mime_type="application/json"))
        return resp.text or "{}"
    return generate
