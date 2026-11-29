"""Compensation (HOW_WE_WORK.md rule 5): how bad x how long decides the amount; the amount decides who approves.

The guide leaves out money amounts, so every number here is an ASSUMPTION and a setting (environment variables):

    share of the nightly rate per affected night   minor 10 %, moderate 25 %, major 50 %, severe 100 %
    Guest Communication (Mia) decides up to         ARBIO_AI_CREDIT_LIMIT_EUR   (default 75 EUR per booking)
    Guest Experience approves up to                 ARBIO_GX_LIMIT_EUR          (default 300 EUR per booking)
    above that: senior people AND Finance           (two tasks: guest_experience lead + finops)

What the guest threatens (a bad review, a chargeback) is not an input of `assess`: it cannot change the amount.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any

SEVERITY_SHARE = {"minor": 0.10, "moderate": 0.25, "major": 0.50, "severe": 1.00}
SEVERITY_HELP = ("minor: an annoyance (a missing item, slow wifi); moderate: part of the flat unusable for a while "
                 "(no hot water for hours, no wifi for a worker); major: the stay is badly hit (no heating overnight, "
                 "dirty on arrival); severe: the flat cannot be used (locked out for the night, uninhabitable)")
DEFAULT_NIGHTLY_EUR = 100   # when the booking has no nightly rate (assumption)


def gc_limit() -> int:
    return int(os.getenv("ARBIO_AI_CREDIT_LIMIT_EUR", "75"))


def gx_limit() -> int:
    return int(os.getenv("ARBIO_GX_LIMIT_EUR", "300"))


@dataclass(frozen=True)
class Assessment:
    severity: str
    hours: float
    nights_affected: int
    amount_eur: int
    approver: str            # guest_communication | guest_experience | senior_and_finance

    def to_dict(self) -> dict:
        return {"severity": self.severity, "hours_affected": self.hours, "nights_affected": self.nights_affected,
                "guide_amount_eur": self.amount_eur, "approver": self.approver,
                "note": "Amounts are Arbio settings (assumptions: the guide leaves amounts out)."}


def approver(total_eur: int) -> str:
    if total_eur <= gc_limit():
        return "guest_communication"
    if total_eur <= gx_limit():
        return "guest_experience"
    return "senior_and_finance"


def assess(severity: str, hours: float, nightly_rate_eur: float | None, already_eur: int = 0) -> Assessment:
    """The guide's amount for a problem: share of the nightly rate x the nights it affected (at least one)."""
    sev = severity if severity in SEVERITY_SHARE else "minor"
    hours = max(0.0, float(hours or 0))
    nights = max(1, math.ceil(hours / 24))
    rate = float(nightly_rate_eur or DEFAULT_NIGHTLY_EUR)
    amount = max(5, int(round(rate * SEVERITY_SHARE[sev] * nights / 5.0) * 5))
    return Assessment(sev, hours, nights, amount, approver(already_eur + amount))


def approval_teams(who: str) -> list[str]:
    """The teams that get the approval task."""
    return {"guest_communication": [], "guest_experience": ["guest_experience"],
            "senior_and_finance": ["guest_experience", "finops"]}[who]


async def request_approval(tickets: Any, ticket_id: str, amount: int, details: str, already: int) -> dict[str, Any]:
    """Above Guest Communication's limit: Guest Experience approves; very large: senior people and Finance too. Due
    times follow the teams' hours (Monday on a weekend)."""
    from app.process import sla
    from app.sim_clock import clock
    who = approver(already + amount)
    teams = approval_teams(who) or ["guest_experience"]
    due = ""
    for team in teams:
        due = sla.task_due(team, "P2_high", clock.now())
        what = "Senior approval (Guest Experience lead) and Finance" if who == "senior_and_finance" else "Approve"
        await tickets.add_task(ticket_id, team=team, due=due, actor="Arbio AI Voice Agent",
                               task=f"{what}: compensation of EUR {amount} ({details[:120]}); EUR {already} already given.")
    return {"approver": who, "answer_by": due,
            "note": f"Above your limit: {' and '.join(teams)} decide by {due}. Tell the guest exactly when they hear back."}
