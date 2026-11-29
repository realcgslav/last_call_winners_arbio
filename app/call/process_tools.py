"""The live call's gates around Arbio's process tools (app/process/tools.py): the same flows as the case worker,
plus the voice channel's rules. Binding steps need the guest's answer to the offer Mia made in this conversation:
a move is confirmed only after offer_move and a clear yes, declined only after a clear no; a parking hold only
after check_parking and a yes."""

from __future__ import annotations

from typing import Any

from app.process import tools as process_tools

OFFER_FOR = {"offer_move": "move", "check_parking": "parking"}   # the tool that makes the offer the guest answers


class ProcessToolsMixin:
    async def run_process_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not (self.booking and self.booking_code.startswith("rsv-")):
            return {"ok": False, "error": "Identify the booking first with lookup_booking."}
        if name not in process_tools.READ_ONLY and not await self.playbook_allows(name):
            return {"ok": False, "not_for_this_problem": True,
                    "error": f"{name} is not part of Arbio's process for the problem the guest described."}
        key = process_tools.NEEDS_YES.get(name)
        if key:
            refused = await self._answer_gate(name, key, args)
            if refused:
                return refused
        tid = await self.case(f"Guest request · {self.booking['flat_name']}", self.last_path or "general_inquiry")
        res = await process_tools.run(self.tickets, self.booking, tid, name, args)
        if res.get("ok") and name in OFFER_FOR:
            self.offer_turn[OFFER_FOR[name]] = self.caller_turns
        if res.get("ok") and key:
            self.offer_turn.pop(key, None)
            self.booked_turn = self.caller_turns
        await self.send("ticket", ticket=self.tickets.get_ticket(tid))
        return res

    async def _answer_gate(self, name: str, key: str, args: dict[str, Any]) -> dict[str, Any] | None:
        if name == "decline_move" and key not in self.offer_turn and args.get("unused_nights_only"):
            return None   # no flat free: cancelling the unused nights needs no offer
        if name == "decline_move":
            if not await self.guest_said_no(key):
                return {"ok": False, "not_confirmed": True, "error": "The guest has not clearly said no to the offered "
                        "move. Ask once whether they are happy to move."}
            return None
        ok, why = await self.guest_confirmed(key)
        return None if ok else self.not_confirmed(f"the {key}", why)

    async def guest_said_no(self, key: str) -> bool:
        """After the offer, the guest's latest answer is a clear no (Decision 1: P(yes to the offer) below 0.3)."""
        since = self.offer_turn.get(key)
        if since is None or self.caller_turns <= since:
            return False
        a = await self.answers_for(self.caller_turns, 5.0) or {}
        return float(a.get("guest_accepts_offer", {}).get("noul", 1.0) or 0) < 0.3
