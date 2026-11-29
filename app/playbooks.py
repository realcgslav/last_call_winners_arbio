"""Problem types Decision 1 routes a conversation to, and what Mia may do for each.

The steps of each type come from Arbio's own process guide (HOW_WE_WORK.md, as data in app/process/guide.py): a
type lists the guide's templates it covers. The speed of a case comes from its priority (app/process/sla.py), not
from the type. `allowed_actions` are the only state-changing actions Mia may run for the type (enforced in
app/call/tools.py `playbook_allows`).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.process import guide

MOVE_ACTIONS = ("hold_flat", "offer_move", "confirm_move", "decline_move")


@dataclass(frozen=True)
class ResolutionPath:
    id: str
    title: str
    team: str
    default_priority: str
    auto_escalate: bool
    summary: str
    allowed_actions: tuple[str, ...]

    @property
    def templates(self) -> tuple[str, ...]:
        return guide.templates_for(self.id)

    @property
    def agent_steps(self) -> tuple[str, ...]:
        """The guide's templates for this type, rendered short (the routing note and the case worker get them)."""
        return tuple(guide.brief(t) for t in self.templates)


PLAYBOOKS: dict[str, ResolutionPath] = {p.id: p for p in (
    ResolutionPath(
        "access_lockout", "Access to the flat", "Guest Communication + Property Management", "P1_urgent", False,
        "Guest cannot get in: code or keypad fails, lock offline or empty battery, key box, gate or house door.",
        ("remote_unlock_door", "reset_smart_lock_pin", "use_backup_key", "dispatch_maintenance", "apply_goodwill_credit",
         *MOVE_ACTIONS)),
    ResolutionPath(
        "cleanliness_housekeeping", "Cleanliness, linen and missing items", "Guest Communication + cleaning partner",
        "P2_high", False,
        "Flat not clean, beds not made, too few towels, missing or broken items, items requested (cot, high chair).",
        ("dispatch_housekeeping", "request_item", "apply_goodwill_credit", *MOVE_ACTIONS)),
    ResolutionPath(
        "utilities_maintenance", "Something in the flat does not work (heating, water, wifi, appliances)",
        "Guest Communication + Property Management", "P2_high", False,
        "Only this flat: heating, hot water, wifi, electricity, an appliance, a smoke detector, a small leak.",
        ("dispatch_maintenance", "apply_goodwill_credit", *MOVE_ACTIONS)),
    ResolutionPath(
        "building_emergency", "Building emergency", "Guest Communication + building management + Property Management",
        "P1_urgent", False,
        "The building, not only this flat: no heating or hot water for the house, no water, power cut, water from the "
        "ceiling, a stuck lift, a broken house door.",
        ("apply_goodwill_credit", *MOVE_ACTIONS)),
    ResolutionPath(
        "noise_neighbor_dispute", "Noise, neighbours and house rules", "Guest Communication + Property Management",
        "P2_high", False,
        "Noise from or against our guests, parties, complaints by building management, pets and house rules.",
        ("send_noise_alert",)),
    ResolutionPath(
        "safety_emergency", "Danger or emergency", "Guest Communication + Property Management lead on duty",
        "P0_critical", True,
        "Someone is in danger: gas smell, fire, smoke, flooding, break-in, a medical emergency, exposed electrics, a "
        "child locked inside.",
        ()),
    ResolutionPath(
        "billing_refund_relocation", "Compensation, refund, move or booking change",
        "Guest Communication + Guest Experience / Central Ops", "P2_high", False,
        "Refund or compensation, move to another flat, extension, late check-out, early check-in, parking, invoices.",
        ("apply_goodwill_credit", "hold_parking", *MOVE_ACTIONS)),
    ResolutionPath(
        "general_inquiry", "Questions about the stay", "Guest Communication", "P4_low", False,
        "Check-in, codes, wifi details, directions, house rules, parking, items, local tips.",
        ("hold_parking", "request_item")),
)}


def get_playbook(path_id: str) -> ResolutionPath:
    return PLAYBOOKS.get(path_id, PLAYBOOKS["general_inquiry"])


def serialize_playbooks() -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "title": p.title,
            "team": p.team,
            "default_priority": p.default_priority,
            "auto_escalate": p.auto_escalate,
            "summary": p.summary,
            "templates": list(p.templates),
            "agent_steps": list(p.agent_steps),
            "allowed_actions": list(p.allowed_actions),
        }
        for p in PLAYBOOKS.values()
    ]
