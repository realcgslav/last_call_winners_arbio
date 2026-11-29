"""Mia's tools at run time: the tool groups, parallel read-only calls, the stay and service guards, and run_tool."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from typing import Any

from google.genai import types

from app import arbio_data, security
from app.call.prompt import FLAT_ACTION_NAMES, MAX_LOOKUPS, TEAMS, model_booking, note_prefix
from app.call.registry import ACTIVE_CALLS, LIVE_CALLS
from app.call.text import clean, tool_detail
from app.playbooks import get_playbook
from app.process import access, compensation, repairs, stays
from app.process import tools as process_tools
from app.process.handover import OWNER_REFUSAL, is_owner
from app.security import LIMITS, scrub
from app.sim_clock import clock
from app.web_search import web_search

log = logging.getLogger("arbio.live")


FLAT_ACTIONS = {"run_flat_action", "book_service", "book_stay_change", "send_access_instructions", "cancel_service",
                "hold_flat", "offer_move", "confirm_move", "decline_move", "hold_parking", "report_building_emergency"}
# Read-only tools: run in parallel when the model asks for several at once.
PARALLEL_TOOLS = {"get_flat_details", "recall", "get_guest_history", "check_wider_problem", "web_search", "check_calendar",
                  "find_alternative_flats", "check_stay_change", "check_service", "check_parking"}
BOOKING_TOOLS = {"book_service", "book_stay_change", "cancel_service"}
CASE_TOOLS = {"create_or_update_ticket", "assign_team_task", "contact", "close_cases"}

SCHEDULE_PRIORITY_WAIT_S = 8.0   # a dispatch waits at most this long for Decision 1 on the current turn
CASE_TITLE_WAIT_S = 3.0   # a new case waits at most this long for Decision 1 to open it under Arbio's category


def security_same_person(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Two bookings of the same person: same full name and the same email or phone on file."""
    norm = lambda x: re.sub(r"\s+", " ", (x or "").strip().lower())
    digits = lambda x: re.sub(r"\D", "", x or "")[-9:]
    return (norm(a.get("guest_name")) == norm(b.get("guest_name")) and bool(norm(a.get("guest_name")))
            and ((norm(a.get("guest_email")) and norm(a.get("guest_email")) == norm(b.get("guest_email")))
                 or (digits(a.get("guest_phone")) and digits(a.get("guest_phone")) == digits(b.get("guest_phone")))))


class ToolsMixin:
    """CallSession methods that execute the Live model's tool calls."""

    # ---------- tools ----------

    async def handle_tool_calls(self, calls: list[Any]) -> None:
        self.tools_running += 1
        try:
            responses = await self._run_calls(calls)
        finally:
            self.tools_running -= 1
            self.last_tool_done = time.monotonic()
        if self.claim_buf is not None and not self.tools_running:
            await self.settle_claim()   # before the model speaks the result: the held claim is released or dropped
        if responses and not self.closed.is_set():
            guidance = self.take_notes()
            if guidance:
                # The tool result is the one channel into a spoken reply that does not interrupt it.
                responses[-1].response["guidance"] = note_prefix(self.nonce) + " ".join(guidance)
                await self.send("supervisor_note", text=" ".join(guidance), speak_now=False, via="tool_result")
            try:
                await self.session.send_tool_response(function_responses=responses)
            except Exception as exc:
                # The Live connection dropped while the tools ran: the model never got the results. After the resume
                # the reprompt carries them, so a booking that succeeded is confirmed, not lost.
                self.live_ok = False
                self.after_resume = True
                self.unsent_tool_results += [f"{r.name}: {json.dumps(r.response.get('result'), ensure_ascii=False, default=str)[:300]}"
                                             for r in responses]
                log.warning("tool response for %s not delivered: %s", self.call_id, type(exc).__name__)

    async def _one_call(self, fc: Any) -> Any:
        args = dict(fc.args or {})
        t0: float | None = None   # set when the tool really runs (telemetry for /tech)
        self.tool_calls += 1
        self.turn_tool_calls += 1
        if self.tool_calls > LIMITS["tool_calls_per_conversation"] or self.turn_tool_calls > LIMITS["tool_calls_per_turn"]:
            result = {"ok": False, "error": "Tool budget for this turn is used up. Answer the guest now with what you "
                                            "have, and give them the next step with a time."}
        else:
            await self.telemetry("tool", name=fc.name, phase="start")
            t0 = time.monotonic()
            try:
                result = await self.run_tool(fc.name, args)
            except Exception as exc:
                ref = security.log_exception(f"tool {fc.name} on {self.call_id}", exc)
                result = {"ok": False, "error": f"The tool failed (ref {ref}). Do not retry it; tell the guest a "
                                                "colleague follows up, with a time."}
        # Everything a tool returns is scrubbed before the model or a browser sees it (codes, other guests' data).
        result = scrub(result, self.booking)
        ok = isinstance(result, dict) and result.get("ok", True) is not False and not result.get("error")
        brief = {k: result.get(k) for k in ("booked", "slot", "until", "who", "price_eur", "cancelled", "status", "case",
                                            "error", "next_slot", "credit_eur", "closed", "visits_cancelled")
                 if isinstance(result, dict) and result.get(k)}
        self.turn_tool_log.append(f"{fc.name}({'ok' if ok else 'failed'}): {json.dumps(brief, ensure_ascii=False, default=str)[:240]}")
        if ok:
            self.done_log.append(self.turn_tool_log[-1])
            self.turn_tools_ok.append(fc.name if fc.name != "run_flat_action" else f"run_flat_action:{args.get('action')}")
            self.actions_done.add(self.turn_tools_ok[-1])
        await self.send("tool", name=fc.name, args=scrub(args, self.booking), result=result)
        if t0 is not None:
            await self.telemetry("tool", name=fc.name, phase="end", ok=ok, ms=int((time.monotonic() - t0) * 1000),
                                 detail=tool_detail(fc.name, args, result, brief, self.booking),
                                 via=result.get("via") if isinstance(result, dict) else None)
        return types.FunctionResponse(id=fc.id, name=fc.name, response={"result": arbio_data.without_vendor_names(result)})

    async def _run_calls(self, calls: list[Any]) -> list[Any]:
        """Read-only lookups run in parallel (they are most of the waiting); anything that changes state runs in order."""
        out: dict[int, Any] = {}
        par = [(i, fc) for i, fc in enumerate(calls) if fc.name in PARALLEL_TOOLS]
        if len(par) > 1:
            res = await asyncio.gather(*[self._one_call(fc) for _, fc in par])
            out.update({i: r for (i, _), r in zip(par, res, strict=True)})
        for i, fc in enumerate(calls):
            if i not in out:
                out[i] = await self._one_call(fc)
        return [out[i] for i in range(len(calls))]

    GOODBYE_RE = re.compile(
        r"\b(bye|goodbye|good night|thanks|thank you|thx|cheers|that'?s all|that'?s it|nothing else|have a (good|nice|great)|"
        r"ciao|tsch(ü|u)ss|danke|auf wiedersehen|sch(ö|o)nen (tag|abend|wochenende)|bis (dann|sp(ä|a)ter|bald)|merci|au revoir|"
        r"bonne (journ(é|e)e|soir(é|e)e)|gracias|adi(ó|o)s|hasta luego|grazie|arrivederci|buona giornata|dzi(ę|e)kuj|dzi(ę|e)ki|"
        r"do widzenia|do zobaczenia|na razie|ok(ay)?,? (great|perfect|cool)|perfekt|super)\b", re.I)

    ASK_HUMAN_RE = re.compile(
        r"\b(human|real person|person|someone|somebody|colleague|manager|supervisor|agent|operator|mensch|mitarbeiter|"
        r"kollegin|kollege|jemand|persona|personne|osoba|człowiek|konsultant)\b", re.I)
    YES_RE = re.compile(r"^\s*(yes|yeah|yep|please|ok|okay|sure|ja|gerne|bitte|oui|sí|si|tak|jo)\b", re.I)

    def transfer_allowed(self) -> tuple[bool, str]:
        last_guest = next((t for r, t in reversed(self.transcript) if r == "guest"), "")
        last_agent = next((t for r, t in reversed(self.transcript) if r == "agent"), "") + " " + self.pending_agent
        a = self.last_answers
        if self.ASK_HUMAN_RE.search(last_guest) and re.search(r"\b(speak|talk|connect|want|need|give|get|sprechen|möchte|will|parler|hablar|rozmawiać)\b", last_guest, re.I):
            return True, "guest asked for a person"
        if self.YES_RE.search(last_guest) and re.search(r"colleague|kolleg|collègue|compañer|someone|person", last_agent, re.I):
            return True, "guest accepted a colleague"
        if a.get("explicit_human_request", {}).get("noul", 0) >= 0.7:
            return True, "Decision 1: guest asked for a person"
        if self.danger_p() >= 0.65:
            return True, "danger"
        if self.last_level == "angry":
            return True, "guest stays very upset"
        return False, ""

    async def book_stay_change(self, chk: dict[str, Any]) -> dict[str, Any]:
        """Templates 1-3: after the guest's yes the change is REQUESTED; the cleaning partner answers today and only
        its yes moves the cleaning and sends the payment link (app/process/stays.py)."""
        label = {"extend": f"Extension until {chk.get('new_departure')}", "late_checkout": f"Late check-out until {chk.get('requested')}",
                 "early_checkin": f"Early check-in from {chk.get('requested')}"}[chk["kind"]]
        tid = await self.case(f"Miscellaneous Requests > {label} · {self.booking['flat_name']}", "billing_refund_relocation", "P3_normal")
        res = await stays.request(self.tickets, self.booking, tid, chk, clock.now(), "Arbio AI Voice Agent")
        await self.send("ticket", ticket=self.tickets.get_ticket(tid))
        return {**res, "case": tid, "price_eur": chk.get("price_eur")}

    async def schedule_priority(self) -> str:
        """Case priority for the staff schedule: Decision 1's (code), never what the model typed into a ticket.
        Waits for Decision 1 on the CURRENT caller turn: the problem is often only described in it ("Hi, it's Anna" was
        P3), and a dispatch booked at P3 gets no weekend emergency slot and can never take a lower job's slot."""
        if self.caller_turns:
            await self.answers_for(self.caller_turns, SCHEDULE_PRIORITY_WAIT_S)
        return self.decision_priority or "P3_normal"

    async def service(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        """check_service / book_service on the shared staff schedule (prices from the reservation page extras)."""
        from app.scheduler import Request, parse_slot
        from app.sim_clock import clock
        kind = args.get("kind", "")
        chk = arbio_data.check_service(self.booking_code, kind, args.get("quantity"), args.get("preferred_time"), now=clock.now())
        if not chk.get("ok") or not chk.get("possible"):
            return chk
        now = clock.now()
        pref = parse_slot(args.get("preferred_time"), now)
        req = Request(booking_code=self.booking_code, job=kind, paid=True, price_eur=chk["price_eur"], quantity=chk["quantity"],
                      not_before=pref)
        for k in ("slot", "partner_hours", "already_planned_that_day"):
            chk.pop(k, None)
        req.case_priority = "P3_normal"   # a paid extra's place never depends on the case priority (no waiting for it)
        if name == "check_service":
            offer = await self.tickets.schedule.offer(req)
            if offer.get("possible"):
                self.offers[kind] = offer["slot_iso"]
                self.offer_turn[f"service:{kind}"] = self.caller_turns
                offer["note"] = ("Offer only, nothing reserved: tell the guest this slot, who comes and the price, and ask if "
                                 "you should book it. Book only after a clear yes.")
            return {**chk, **offer}
        want = args.get("slot")
        offered = self.offers.get(kind)
        if not offered:
            # Booked only after a server-side check in this conversation (the guest heard the slot and the price).
            return {"ok": False, "error": "Call check_service first, tell the guest the slot and the price, and book only "
                                          "after they agree."}
        self.booked_turn = self.caller_turns
        ok, why = await self.guest_confirmed(f"service:{kind}", price=chk["price_eur"])
        if not ok:
            return self.not_confirmed(f"the {chk['service']} at {self.offer_label(kind)} for EUR {chk['price_eur']}", why)
        if want:
            w = parse_slot(want, now)
            o = parse_slot(offered, now) if offered else None
            req.want_start = o if (o and w and w.strftime("%H:%M") == o.strftime("%H:%M")) else w
        elif offered:
            req.want_start = parse_slot(offered, now)
        tid = await self.case(f"Miscellaneous Requests > {chk['service']} · {self.booking['flat_name']}", "cleanliness_housekeeping", "P3_normal")
        req.ticket_id = tid
        res = await self.tickets.schedule.book(req)
        if res.get("slot_taken"):
            self.offers[kind] = res["next_slot_iso"]
            self.offer_turn[f"service:{kind}"] = self.caller_turns   # a new offer: needs its own yes
            await self.tickets.add_event(tid, actor="Arbio staff schedule", event_type="schedule_stale",
                                         message=f"Offered {res['offered']} was taken meanwhile; next real slot {res['next_slot']} ({res['who']}).")
            return {**chk, **res}
        if not res.get("ok"):
            return {**chk, **res}
        self.offers.pop(kind, None)
        self.offer_turn.pop(f"service:{kind}", None)
        if not res.get("already_booked") and not res.get("rescheduled_from"):
            await self.tickets.add_event(tid, actor="Arbio AI Voice Agent", event_type="service_booked",
                                         message=f"Booked: {chk['service']} x{chk['quantity']} on {res['slot']}-{res['until']} with "
                                                 f"{res['who']} for EUR {chk['price_eur']}. Payment link sent to the guest.",
                                         metadata={**chk, **res})
        await self.send("ticket", ticket=self.tickets.get_ticket(tid))
        return {**chk, **res, "price_eur": chk["price_eur"],
                "note": "Tell the guest it is booked for that exact time, who comes, the price, and that the payment link is on its way."}

    def goodbye_instruction(self, t: dict[str, Any]) -> dict[str, Any]:
        agent = (t.get("assigned_agent") or "a colleague").split(" (")[0]
        self.goodbye_requested = True
        return {
            "case": t["id"], "colleague": agent,
            "say_now": f"In one or two short, natural sentences: say you are connecting them right now to {agent}, "
                       f"who already has case {t['id']}, so they will not need to repeat anything. Then stop talking.",
        }

    def stay_guard(self, name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        """Nothing is done to a flat for a guest who is not staying there (a past guest's flat may have a new guest)."""
        if not (self.booking and self.booking_code.startswith("rsv-")):
            return None
        phase = arbio_data.stay_phase(self.booking_code)
        money_only = name == "run_flat_action" and args.get("action") == "apply_goodwill_credit"   # fine for past guests
        touches_flat = (name in FLAT_ACTIONS and not money_only) or (name == "check_service") or (
            name == "check_stay_change" and args.get("kind") in ("extend", "late_checkout"))
        if phase == "past" and touches_flat:
            return {"ok": False, "past_stay": True, "error": (
                f"The booking you have for this caller ({self.booking.get('flat_name', 'the flat')}) ended on {self.booking.get('check_out')}. "
                "Nothing can be sent to or changed in that flat. Do not argue about dates: say ONCE, kindly, which booking "
                "you see, and ask whether they are staying with Arbio now under another booking (then lookup_booking with "
                "their full name and the reservation id or the email on that booking). Meanwhile help with what you can.")}
        if phase == "upcoming" and name in ("run_flat_action", "book_service", "check_service", "cancel_service") and not money_only:
            return {"ok": False, "error": f"The stay starts on {self.booking['check_in']}. Services and actions in the flat start then; "
                                          "you can still plan things for the arrival (early check-in, items, questions)."}
        return None

    def compensation_gate(self, args: dict[str, Any], amount: int) -> dict[str, Any] | None:
        """Rule 5: the amount follows how bad and how long (app/process/compensation.py), never what the guest
        threatens. More than the guide's amount for this problem is refused, whoever asks."""
        if args.get("severity") not in compensation.SEVERITY_SHARE or args.get("hours_affected") is None:
            return {"ok": False, "error": "Say how bad (severity: " + compensation.SEVERITY_HELP + ") and how long "
                                          "(hours_affected) the problem was: the amount follows from them."}
        r = arbio_data._reservation(self.booking_code) if self.booking_code.startswith("rsv-") else None
        a = compensation.assess(args["severity"], float(args["hours_affected"]),
                                ((r or {}).get("pricing") or {}).get("nightlyRate"), self.tickets.credit_total(self.booking_code))
        if amount > a.amount_eur:
            return {"ok": False, "too_much": True, **a.to_dict(), "error": (
                f"Arbio's amount for a {a.severity} problem over {a.hours:g} h is EUR {a.amount_eur}: offer that, not "
                f"EUR {amount}. A review threat or a demand does not change it.")}
        return None

    def routed_paths(self) -> set[str]:
        """The playbooks Decision 1 routed this conversation's guest turns to. Decision 1 reads the conversation, never
        a tool result, so a web page or another tool's output cannot add a path."""
        return {a["resolution_path"]["choice"] for a in self.turn_answers.values()
                if (a.get("resolution_path") or {}).get("confidence", 0) >= 0.5
                and (a.get("caller_described_problem") or {}).get("noul", 1.0) >= 0.6}

    async def playbook_allows(self, action: str) -> bool:
        """A flat action must be one the playbook of the guest's problem allows (ResolutionPath.allowed_actions): a
        remote unlock for a lockout, never for a noise complaint, whatever put it into the model's head."""
        def fits() -> bool:
            return any(action in get_playbook(p).allowed_actions for p in self.routed_paths())
        if fits():
            return True
        await self.answers_for(self.caller_turns, 4.0)   # this turn's verdict may route to the problem the action is for
        return fits() or not self.routed_paths()          # no verdict at all (Decision 1 down): the action's own gates decide

    async def run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        guard = self.stay_guard(name, args)
        if guard:
            return guard
        if not self.caller_turns and (name in FLAT_ACTIONS or name in CASE_TOOLS):
            # The greeting comes from the memory brief (yesterday's wifi problem): nothing is opened, booked or sent
            # before the guest has said what they need in this conversation.
            return {"ok": False, "error": "The guest has not said anything yet in this conversation. Greet them and ask "
                                          "what you can do; act only on what they say now."}
        if self.locked_down and name in ("lookup_booking", "web_search", "get_guest_history", "check_case_patterns"):
            return {"ok": False, "error": "Not available in this conversation. Help the guest with their own stay only."}
        if name == "lookup_booking":
            if self.booking and self.booking_code != "UNVERIFIED-CALLER":
                # The one exception: the caller ID matched an old (past) stay of this person, and they are staying now
                # under another booking of THEIR OWN (same name and the same email or phone): that one is theirs.
                if (self.booking_code.startswith("rsv-") and arbio_data.stay_phase(self.booking_code) == "past"
                        and self.failed_lookups < MAX_LOOKUPS):
                    found = self.tickets.verify_caller(
                        full_name=str(args.get("full_name") or "")[:120], reservation_id=str(args.get("reservation_id") or "")[:64],
                        phone=str(args.get("phone") or "")[:40], email=str(args.get("email") or "")[:120])
                    same = found and found["booking_code"] != self.booking_code and security_same_person(found, self.booking)
                    if same:
                        self.booking = found
                        self.ticket_id = None
                        self.adopt_open_case()
                        if self.started.is_set() and self in ACTIVE_CALLS:
                            LIVE_CALLS[found["booking_code"]] = self
                        await self.send("status", state="identified", booking=found)
                        await self.telemetry("identified", booking=security.public_booking(found, staff=True))
                        return {"ok": True, "verified": True, "switched_from_past_stay": True,
                                "booking": {"first_name": (found.get("guest_name") or "").split()[0], "flat_name": found["flat_name"],
                                            "check_in": found["check_in"], "check_out": found["check_out"],
                                            "booking_code": found["booking_code"]},
                                "stay_status": arbio_data.stay_phase(found["booking_code"])}
                    self.failed_lookups += 1
                return {"ok": False, "error": "This conversation belongs to one booking. Information about other guests or bookings "
                                              "is never shared; the other guest must contact Arbio themselves."}
            if self.failed_lookups >= MAX_LOOKUPS:
                return {"ok": False, "error": "Too many unsuccessful checks. Do not try again: offer general help, or ask the "
                                              "guest to use the link on their reservation page or write from the booking's email."}
            found = self.tickets.verify_caller(
                full_name=str(args.get("full_name") or args.get("query") or "")[:120],
                reservation_id=str(args.get("reservation_id") or "")[:64], phone=str(args.get("phone") or "")[:40],
                email=str(args.get("email") or "")[:120])
            if not found:
                self.failed_lookups += 1
                return {"ok": False, "error": "Could not verify the caller. Ask for the full name on the booking and one more "
                                              "fact: the reservation id, or the phone or email on the booking. Do not say which part did not match."}
            self.booking = found
            self.adopt_open_case()
            if self.started.is_set() and self in ACTIVE_CALLS:
                LIVE_CALLS[found["booking_code"]] = self
            await self.send("status", state="identified", booking=found)
            await self.telemetry("identified", booking=security.public_booking(found, staff=True))
            first = (found.get("guest_name") or "").split()[0]
            return {"ok": True, "verified": True,
                    "booking": {"first_name": first, "flat_name": found["flat_name"], "check_in": found["check_in"],
                                "check_out": found["check_out"], "booking_code": found["booking_code"]},
                    "memory": self.memory_brief() or "No earlier history.",
                    "stay_status": arbio_data.stay_phase(found["booking_code"]) if found["booking_code"].startswith("rsv-") else "unknown",
                    "open_cases": [{"id": t["id"], "title": t["title"], "status": t["status"]} for t in found.get("open_tickets", [])]}
        if name == "get_flat_details":
            if not self.booking:
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            if self.booking_code.startswith("rsv-") and arbio_data.available():
                return arbio_data.flat_context_plus(self.booking_code, args.get("issue", ""))
            return {"ok": True, "booking": model_booking(self.booking)}
        if name == "recall":
            if not self.booking:
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            from app.memory_index import recall
            return await recall(self.booking_code, args.get("question", ""), self.tickets, self.engine)
        if name == "get_guest_history":
            if not (self.booking and self.booking_code.startswith("rsv-")):
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            h = arbio_data.guest_history(self.booking_code)
            h["earlier_conversations_with_you"] = self.tickets.recent_conversations(self.booking_code, 10)
            h["cases"] = [{"id": t["id"], "status": t["status"], "title": t["title"]} for t in self.booking.get("open_tickets", [])]
            return h
        if name in ("check_wider_problem", "check_calendar", "find_alternative_flats"):
            if not (self.booking and self.booking_code.startswith("rsv-")):
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            if name == "check_wider_problem":
                return arbio_data.wider_problem(self.booking_code, args.get("issue", ""))
            if name == "check_calendar":
                return arbio_data.calendar(self.booking_code, int(args.get("days") or 7))
            return arbio_data.alternatives(self.booking_code, args["check_in"], args["check_out"], args.get("guests"))
        if name == "contact":
            if not self.booking:
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            if is_owner(args.get("who", "")):
                return {"ok": False, "error": OWNER_REFUSAL}
            self.tickets.emergencies.log_call(self.booking_code, str(args.get("who", "")), clock.now())
            await self.case(f"Guest request · {self.booking['flat_name']}", self.last_path or "general_inquiry")
            msg = f"{args.get('channel', 'phone').capitalize()} to {args.get('who')}: {args.get('message', '')}"
            t = await self.tickets.add_event(self.ticket_id, actor="Arbio AI Voice Agent", event_type="contact", message=msg)
            await self.send("ticket", ticket=t)
            return {"ok": True, "note": "Done. Their answer comes later. Tell the guest you just called and when you will update them; "
                                        "create an assign_team_task for the follow-up time if you promise one."}
        if name == "end_conversation":
            last = next((t for r, t in reversed(self.transcript) if r == "guest"), "")
            if not self.end_requested and not self.GOODBYE_RE.search(last):
                return {"ok": False, "error": "The guest has not said goodbye: do not end the conversation. Answer them and "
                                              "ask if there is anything else."}
            self.end_requested = True
            self.goodbye_output = self.goodbye_output or bool(clean(self.pending_agent))
            self.goodbye_requested = True
            self.old_turn_pending = False
            self.handoff_at = self.handoff_at or time.monotonic()
            self.ending_at = time.monotonic() + 20
            return {"ok": True, "note": "Say a short warm goodbye now (one sentence). The call ends after it."}
        if name == "send_access_instructions":
            if not self.booking:
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            ch = args.get("channel", "sms")
            dest = self.booking.get("guest_phone") if ch == "sms" else self.booking.get("guest_email")
            masked = (dest[:4] + "…" + dest[-3:]) if dest and len(dest) > 8 else "the contact on the booking"
            if self.ticket_id:
                await self.tickets.add_event(self.ticket_id, actor="Arbio AI Voice Agent", event_type="access_sent",
                                             message=f"Check-in instructions and codes sent by {ch} to {masked}")
            return {"ok": True, "sent_to": masked, "note": "Tell the guest it is on its way and that the reservation page also has it under 'See how to get in'."}
        if name in ("check_service", "book_service"):
            if not (self.booking and self.booking_code.startswith("rsv-")):
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            return await self.service(name, args)
        if name == "cancel_service":
            if not (self.booking and self.booking_code.startswith("rsv-")):
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            kind = str(args.get("kind") or "")
            mine = [b for b in self.tickets.schedule.guest_bookings(self.booking_code) if not kind or b["job"] == kind]
            if not mine:
                return {"ok": False, "error": f"This guest has no {kind.replace('_', ' ') or 'booking'} to cancel.",
                        "bookings": self.tickets.schedule.guest_bookings(self.booking_code)}
            self.booked_turn = self.caller_turns
            self.offer_turn.setdefault(f"cancel:{kind}", max(0, self.caller_turns - 2))
            ok, why = await self.guest_confirmed(f"cancel:{kind}", "guest_asks_cancel")
            if not ok:
                return self.not_confirmed(f"cancelling the {mine[0]['title'].lower()} at {mine[0]['slot']}", why)
            self.offer_turn.pop(f"cancel:{kind}", None)
            res = await self.tickets.schedule.cancel(self.booking_code, kind or None, reason=str(args.get("reason") or "guest cancelled")[:200])
            if res.get("ok") and self.ticket_id:
                await self.send("ticket", ticket=self.tickets.get_ticket(self.ticket_id))
            return res
        if name in ("check_stay_change", "book_stay_change"):
            if not (self.booking and self.booking_code.startswith("rsv-")):
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            kind, value = str(args.get("kind", "")), str(args.get("value", ""))[:20]
            try:
                chk = arbio_data.check_stay_change(self.booking_code, kind, value)
            except ValueError:
                return {"ok": False, "error": "value must be YYYY-MM-DD (extend) or HH:MM (late check-out / early check-in)"}
            if name == "check_stay_change" or not chk.get("ok"):
                if chk.get("ok") and chk.get("possible"):
                    self.stay_checks[kind] = value
                    self.offer_turn[f"stay:{kind}"] = self.caller_turns
                elif chk.get("ok"):
                    # Not as asked, but the closest possible time/date is what Mia will offer: that is the offer.
                    alt = {"late_checkout": chk.get("latest_possible"), "early_checkin": chk.get("earliest_possible"),
                           "extend": chk.get("possible_until")}.get(kind)
                    std = chk.get("standard")
                    if alt and alt != std:
                        self.stay_checks[kind] = alt
                        self.offer_turn[f"stay:{kind}"] = self.caller_turns
                        chk["closest_possible_offer"] = (f"Offer {alt} instead (same price rule); book it with value '{alt}' "
                                                         "after the guest's clear yes.")
                return chk
            if self.stay_checks.get(kind) != value:
                # Booked only after the server-side check for exactly this change, so the guest heard this price.
                return {"ok": False, "error": "Call check_stay_change for exactly this change first, tell the guest the price, "
                                              "and book only after they agree."}
            if not chk.get("possible"):
                return {"ok": False, "error": "Not possible as requested.", **chk}
            self.booked_turn = self.caller_turns
            ok, why = await self.guest_confirmed(f"stay:{kind}", price=chk.get("price_eur"))
            if not ok:
                return self.not_confirmed(f"the {kind.replace('_', ' ')} ({value}, EUR {chk.get('price_eur')})", why)
            self.stay_checks.pop(kind, None)
            self.offer_turn.pop(f"stay:{kind}", None)
            return await self.book_stay_change(chk)
        if name == "check_case_patterns":
            from app.agent_insights import case_patterns
            return await case_patterns(args.get("problem_type"))
        if name == "web_search":
            self.web_searches += 1
            if self.web_searches > LIMITS["web_search_per_conversation"]:
                return {"ok": False, "error": "Web search limit for this conversation reached. Use what you already found."}
            return await web_search(str(args.get("query", "")), caller=self.booking_code,
                                    sensitive=security.sensitive_values(self.booking))
        if name == "assign_team_task":
            await self.case(f"Guest request · {(self.booking or {}).get('flat_name', 'flat unknown')}", self.last_path or "general_inquiry")
            team = args.get("team") if args.get("team") in TEAMS else "guest_communication"
            t = await self.tickets.add_task(self.ticket_id, team=team, task=str(args.get("task", ""))[:500],
                                            due=str(args.get("due", "today"))[:60])
            await self.send("ticket", ticket=t)
            return {"ok": True, "case": self.ticket_id, "note": "Task recorded. Tell the guest who handles it and when they will hear back."}
        if name == "create_or_update_ticket":
            if not self.ticket_id and self.caller_turns:
                # Decision 1 on this turn opens the case under Arbio's category for what the guest said now. The
                # model's own title can come from the memory brief (yesterday's wifi problem for today's hot water).
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.turn_applied.setdefault(self.caller_turns, asyncio.Event()).wait(),
                                           CASE_TITLE_WAIT_S)
            self.adopt_open_case()
            if not self.ticket_id and self.closed_at_turn == self.caller_turns:
                return {"ok": True, "note": "The guest's requests were just closed: there is no case to update."}
            if args.get("priority") == "P0_critical" and self.danger_p() < 0.65:
                args["priority"] = "P1_urgent"  # P0 is reserved for danger
            t = await self.tickets.create_or_update_ticket(
                booking_code=self.booking_code, title=args.get("title", "Guest issue"),
                description=args.get("description", ""), resolution_path=args.get("resolution_path", "general_inquiry"),
                priority=args.get("priority"), ticket_id=self.ticket_id,
            )
            self.ticket_id = t["id"]
            await self.send("ticket", ticket=t)
            return {"ok": True, "ticket_id": t["id"], "priority": t["priority"], "team": t["assigned_team"], "sla_minutes": t["sla_minutes"]}
        if name == "run_flat_action":
            if not self.booking or self.booking_code == "UNVERIFIED-CALLER":
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            if args.get("action") not in FLAT_ACTION_NAMES:
                return {"ok": False, "error": "unknown action"}
            if not await self.playbook_allows(args["action"]):
                return {"ok": False, "not_for_this_problem": True, "error": (
                    f"{args['action']} is not an action for the problem the guest described. Act only on what the guest "
                    "asked for; if something else is needed, ask the guest or give the team a task.")}
            if args["action"] == "dispatch_housekeeping":
                # Free (and 1000 priority points) only for Arbio's fault, judged by Decision 1 on the conversation, never
                # by the model: a towel change because the guest used theirs is a paid extra.
                if self.fault_p < 0.5 and self.caller_turns:
                    a = await self.answers_for(self.caller_turns, 4.0)
                    self.fault_p = max(self.fault_p, float((a or {}).get("arbio_fault", {}).get("noul", 0) or 0))
                if self.fault_p >= 0.5:
                    # The conversation shows a fault, but is THIS job the fix for it (towels because of mould are not)?
                    try:
                        jp = (await self.engine.ask(
                            f"CONVERSATION:\n{self.transcript_text(10)}\n\nJOB TO SEND FOR FREE: {str(args.get('details') or '')[:300]}",
                            {"job_fixes_fault": "Does THIS job fix something Arbio got wrong in the flat (not cleaned, dirty or "
                                                "missing on arrival, mould, a defect), rather than an extra service the guest "
                                                "wants (fresh towels because theirs are used or dirty from their own use, an "
                                                "extra cleaning, more towels)?"})).get("job_fixes_fault", 1.0)
                    except Exception:
                        jp = 1.0   # Decision 1 unavailable: the conversation-level verdict stands
                    if jp < 0.5:
                        self.fault_job_refused = True
                if self.fault_p < 0.5 or getattr(self, "fault_job_refused", False):
                    self.fault_job_refused = False
                    return {"ok": False, "not_arbio_fault": True, "error": (
                        "Not a free fix: nothing in this conversation shows it is Arbio's fault (dirty or missing on arrival, "
                        "mould, a defect). It is an extra: use check_service (express_cleaning or towel_change), tell the "
                        "guest the slot and the price, and book it only after a clear yes.")}
            if args["action"] == "dispatch_maintenance" and (refused := repairs.missing_remote_try(args.get("tried"))):
                return refused
            if args["action"] == "apply_goodwill_credit":
                try:
                    amt = int(args.get("amount_eur") or 0)
                except (TypeError, ValueError):
                    amt = 0
                if refused := self.compensation_gate(args, amt):
                    return refused
                t_off = self.offered_credit_turn(amt)
                if t_off is None:
                    return {"ok": False, "not_confirmed": True, "error": (
                        f"Not applied: offer the goodwill first (\"I can give you EUR {amt} credit for this, shall I?\") "
                        "and apply it after the guest's clear yes.")}
                self.offer_turn["credit"] = t_off
                ok, why = await self.guest_confirmed("credit")
                self.booked_turn = self.caller_turns
                if not ok:
                    return self.not_confirmed(f"a goodwill credit of EUR {amt}", why)
                self.offer_turn.pop("credit", None)
            if args["action"] in ("dispatch_housekeeping", "dispatch_maintenance"):
                # The staff booking hangs on the case (task, priority): make sure there is one.
                await self.case(f"{'Cleaning' if args['action'] == 'dispatch_housekeeping' else 'Repair'} · {self.booking['flat_name']}",
                                self.last_path or ("cleanliness_housekeeping" if args["action"] == "dispatch_housekeeping"
                                                   else "utilities_maintenance"))
            res = await self.tickets.execute_flat_action(
                booking_code=self.booking_code, action=args["action"], ticket_id=self.ticket_id,
                amount_eur=args.get("amount_eur"), details=args.get("details") or args.get("item") or "",
                case_priority=await self.schedule_priority() if args["action"].startswith("dispatch_") else None,
                tried=str(args.get("tried") or "")[:300], guest_agrees_visit=args.get("guest_agrees_visit"),
            )
            if res.get("requires_team_approval") and self.ticket_id:
                res.update(await compensation.request_approval(self.tickets, self.ticket_id, int(args.get("amount_eur") or 0),
                                                  str(args.get("details") or ""), res.get("already_applied_eur", 0)))
                return res
            if not res.get("ok"):
                self.failed_actions.append(args["action"])
                if res.get("needs_field_ops") and not res.get("no_backup"):
                    # Template 6: remote open failed. Next the backup key, else no way in (on call / locksmith + a move).
                    # Not a reason to pass the guest on: Mia stays with the guest.
                    tid = await self.case(f"Access · {self.booking['flat_name']}", "access_lockout", "P1_urgent")
                    if access.backup_key(self.booking_code):
                        res["note"] = ("Remote open failed. Next step: the backup key (run_flat_action use_backup_key). "
                                       "Stay with the guest until they are inside.")
                    else:
                        res.update(await access.no_way_in(self.tickets, self.booking, tid, "lock offline, no backup key",
                                                          "Arbio AI Voice Agent"))
                    await self.send("ticket", ticket=self.tickets.get_ticket(tid))
            return res
        if name == "list_cases":
            if not self.booking:
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            return self.case_overview()
        if name == "close_cases":
            if not self.booking:
                return {"ok": False, "error": "Identify the booking first with lookup_booking."}
            return await self.close_cases(args)
        if name == "transfer_to_human":
            if self.escalated:
                t = self.tickets.get_ticket(self.ticket_id) if self.ticket_id else None
                if self.goodbye_requested:   # the transfer line is already being said: never twice
                    return {"ok": True, "note": "The transfer is already happening and has been announced. Say nothing more."}
                return {"ok": True, "note": "The transfer is already happening.", **(self.goodbye_instruction(t) if t else {})}
            allowed, why = self.transfer_allowed()
            if not allowed:
                return {"ok": False, "not_yet": (
                    "Do not transfer yet: the guest has not asked for a person, there is no danger, and they have not stayed "
                    "very upset after you tried. Keep helping: act, give a time. If you think a colleague would "
                    "help, ASK the guest whether they want one; if they say yes, call transfer_to_human again.")}
            t = await self.handoff(reason="Agent decided: " + args.get("reason", ""), queue="guest_communication",
                                   priority="P1_urgent", path=self.last_path or "general_inquiry", announce=False)
            if not t:
                return {"ok": True, "note": "Transfer already in progress. Say nothing more."}
            return {"ok": True, **self.goodbye_instruction(t)}
        if name in process_tools.LIVE_TOOLS:
            return await self.run_process_tool(name, args)
        return {"ok": False, "error": f"Unknown tool {name}"}
