"""When a case is done (HOW_WE_WORK.md rule 4): only when the fix is confirmed and the guest has been told.

One check for both channels (the live call's close_cases and the case worker's update_case): Decision 1 reads the
conversation and must find that the GUEST said the request is fixed, solved or no longer needed. A team's report, a
refund or a credit alone never closes a case. Decision 1 unavailable: the case stays open (fail safe).
"""

from __future__ import annotations

from typing import Any

from app import security

QUESTION = ("In their recent messages, has the GUEST asked to close one or more of their requests, or said that a request "
            "is fixed, solved, obsolete or no longer needed?")
THRESHOLD = 0.6


async def guest_confirms(engine: Any, conversation: str) -> bool:
    try:
        r = await engine.ask(f"CONVERSATION:\n{conversation}", {"closes": QUESTION})
    except Exception as exc:
        security.log_exception("closing check", exc)
        return False
    return r.get("closes", 0.0) >= THRESHOLD


NOT_CONFIRMED = ("Not closed: a case is done only when the fix is confirmed and the guest was told (Arbio rule 4), and "
                 "the guest has not said it is fixed or no longer needed. Ask the guest; a refund or a team's report "
                 "alone does not close it.")
