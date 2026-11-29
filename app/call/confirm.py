"""Book only on a clear yes, and do book on one: Decision 1's verdict on the guest turn after an offer."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import Any

from app import security

log = logging.getLogger("arbio.live")


class ConfirmationMixin:
    """CallSession methods that gate bookings, credits and cancellations on the guest's confirmation."""

    # ---------- confirmation: book only on a clear yes, and do book on one ----------

    async def answers_for(self, turn: int, wait: float = 5.0) -> dict[str, Any] | None:
        ev = self.turn_events.setdefault(turn, asyncio.Event())
        if not ev.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(ev.wait(), wait)
        return self.turn_answers.get(turn)

    NO_RE = re.compile(r"^\s*(no|nope|nein|non|nie|not yet|wait|hold on|stop|moment)\b|\b(don't|do not|nicht|pas encore|"
                       r"cancel|storn|annul)\b", re.I)
    YES_STRONG_RE = re.compile(r"^\s*(yes|yeah|yep|yup|sure|ok|okay|perfect|great|deal|go ahead|book it|do it|please do|"
                               r"ja|jawohl|gerne|passt|oui|d'accord|sí|si|vale|tak|dobrze|sì|va bene)\b[^?]*$", re.I)

    EXPLICIT_YES_RE = re.compile(
        r"^\W*(yes|yeah|yep|ok|okay|sure|perfect|great)?\W*(please\W*)?(book it|go ahead|do it|let'?s do it|book (that|the)|"
        r"ja\W*(bitte|gerne)|buch\w*\s+(das|es|mir|uns|den|die)|mach (das|es)|bestätige|oui\W*(s'il vous pla[iî]t|svp)|"
        r"r[ée]serve[zr]?|vas-?y|s[ií]\W*(por favor)|res[ée]rv(a|alo|elo)|adelante|s[iì]\W*grazie|prenota|tak\W*(prosz[eę])|"
        r"zarezerwuj|yes\W*(please|book))|\b(please book it|book it,? please|go ahead and book|bitte buchen|buchen Sie (das|es))", re.I)

    async def guest_confirmed(self, key: str, question: str = "guest_accepts_offer", price: Any = None) -> tuple[bool, str]:
        """True only when the guest, after the offer was made, clearly said yes (Decision 1 on the guest turns since).
        A paid offer counts only once Mia has said its price: a yes to "I can extend your check-out" is no yes to EUR 30."""
        since = self.offer_turn.get(key)
        if since is None:
            return False, "no offer"
        if price and not self.amount_said_since(since, int(price)):
            return False, f"the guest has not heard the price (EUR {price})"
        turns = list(range(since + 1, self.caller_turns + 1))
        if not turns:
            return False, "the guest has not answered the offer yet"
        last = next((t for r, t in reversed(self.transcript) if r == "guest"), "")
        # "no wait" / "cancel" makes a yes much less likely ("no need for a colleague, book it" is still a yes):
        # then only a very sure Decision 1 counts.
        doubt = question == "guest_accepts_offer" and bool(self.NO_RE.search(last)) and not self.YES_STRONG_RE.search(last) \
            and not self.EXPLICIT_YES_RE.search(last)
        explicit = bool(self.EXPLICIT_YES_RE.search(last))
        best = 0.0
        for t in turns[-2:]:
            a = await self.answers_for(t, 5.0 if t == turns[-1] else 0.1)
            if a is None:
                continue
            p = float(a.get(question, {}).get("noul", 0) or 0)
            if question == "guest_asks_cancel":
                p = max(p, float(a.get("guest_accepts_offer", {}).get("noul", 0) or 0) if t == turns[-1] else p)
            best = max(best, p)
        if best == 0.0 and not any(self.turn_answers.get(t) for t in turns[-2:]):
            # Decision 1 unavailable: only a short, unambiguous yes counts.
            return bool(self.YES_STRONG_RE.search(last)) and len(last.split()) <= 8, "fallback"
        # A clear "yes, book it" followed by a practical question ("how do I pay?") is still a yes.
        if doubt:
            return best >= 0.85, f"P(yes)={best:.2f}, the message also says no/wait"
        return best >= 0.6 or (explicit and best >= 0.3), f"P(yes)={best:.2f}"

    def not_confirmed(self, what: str, why: str) -> dict[str, Any]:
        return {"ok": False, "not_confirmed": True, "error": (
            f"Not done: the guest has not clearly said yes to {what} ({why}). Ask ONE short question to confirm it "
            "(the exact time and price), and do it only after a clear yes. Do not say it is booked.")}

    async def check_unbooked_yes(self, turn: int) -> None:
        """The reverse rule: the guest clearly said yes to an open offer, but Mia's reply did not book it: book now."""
        try:
            a = self.turn_answers.get(turn) or {}
            if float(a.get("guest_accepts_offer", {}).get("noul", 0) or 0) < 0.75 or turn in self.yes_nudged:
                return
            open_offers = [k for k, t in self.offer_turn.items() if t < turn and k.startswith(("service:", "stay:"))]
            if not open_offers:
                return
            # Give Mia her own turn first (up to 25 s, while she is still answering or running tools).
            for _ in range(50):
                if self.booked_turn >= turn or self.closed.is_set() or self.handoff_at or self.caller_turns != turn:
                    return
                if self.waiting_turn is None and not self.agent_speaking and not self.tools_running and not self.gate_closed():
                    break
                await asyncio.sleep(0.5)
            await asyncio.sleep(1.0)
            if self.booked_turn >= turn or self.caller_turns != turn or self.tools_running or self.closed.is_set():
                return
            since_yes = [t for r, t in self.transcript[self.last_guest_index() + 1:] if r == "agent"]
            if since_yes and since_yes[-1].rstrip().endswith("?"):
                return   # Mia asked something back: the guest's answer comes first, never a second reply on top
            self.yes_nudged.add(turn)
            k = open_offers[-1]
            if k.startswith("service:"):
                kind = k.split(":", 1)[1]
                what = f"book_service kind={kind} slot='{self.offer_label(kind)}'"
            else:
                kind = k.split(":", 1)[1]
                what = f"book_stay_change kind={kind} value='{self.stay_checks.get(kind)}'"
            log.info("guest said yes on %s turn %s but nothing was booked: nudging (%s)", self.call_id, turn, what)
            await self.note(speak_now=True, kind="correction", text=(
                f"The guest clearly said yes to your offer. Call {what} now, then confirm it in one short sentence "
                "with the time and price. Do not ask again."))
        except Exception as exc:
            security.log_exception("check_unbooked_yes", exc)

    def last_guest_index(self) -> int:
        return max((i for i, (r, _) in enumerate(self.transcript) if r == "guest"), default=-1)

    def amount_said_since(self, turn: int, amount: int) -> bool:
        """Did one of Mia's replies after the guest's `turn`-th message mention this amount?"""
        rx = re.compile(rf"(?<![\d.,]){amount}(?![\d])")
        guest_turns = 0
        for role, text in self.transcript:
            guest_turns += role == "guest"
            if role == "agent" and guest_turns >= turn and rx.search(text):
                return True
        return False

    def offered_credit_turn(self, amount: int) -> int | None:
        """The caller turn during which Mia mentioned this amount to the guest (the offer), or None."""
        if amount <= 0:
            return None
        guest_turns, found = 0, None
        rx = re.compile(rf"(?<![\d.,]){amount}(?![\d])")
        # An amount written out in words ("pięćdziesiąt euro") still is an offer of money.
        money = re.compile(r"(€|\beur\w*|\beuro\w*|credit|gutschrift|kulanz|zwrot|rembours|reembols|rimbors|goodwill|"
                           r"geste|gesto|compensat|entschädig|rekompens)", re.I)
        for role, text in self.transcript:
            if role == "guest":
                guest_turns += 1
            elif rx.search(text) or (money.search(text) and not re.search(r"\d{2,}", text)):
                found = guest_turns
        return found

    def offer_label(self, kind: str) -> str:
        from app.scheduler import label, parse_slot
        from app.sim_clock import clock
        iso = self.offers.get(kind)
        t = parse_slot(iso, clock.now()) if iso else None
        return label(t) if t else (iso or "")
