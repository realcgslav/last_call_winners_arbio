"""Resolution playbooks and routing paths for Arbio flat complaints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ResolutionPath:
    id: str
    title: str
    team: str
    default_priority: str
    sla_minutes: int
    auto_escalate: bool
    summary: str
    agent_steps: tuple[str, ...]
    allowed_actions: tuple[str, ...]   # the only flat actions Mia may run for this problem (enforced in app/call/tools.py)


PLAYBOOKS: dict[str, ResolutionPath] = {
    # Steps follow Arbio's "How we work" guide (HOW_WE_WORK.md); SLA: urgent at once, high 2 h,
    # medium same working day, low 24 h. Live handoff of the caller is never a step: teams get tasks.
    "access_lockout": ResolutionPath(
        id="access_lockout", title="Access to the flat", team="Guest Communication + Property Management",
        default_priority="P1_urgent", sla_minutes=15, auto_escalate=False,
        summary="Guest cannot get in: code or keypad fails, lock offline or empty battery, key box, gate or house door.",
        agent_steps=(
            "Stay on the line until the guest is inside. Find out which door fails (gate, house door, apartment door) and "
            "how it opens (smart lock or physical key): a key locked inside needs someone with the spare key.",
            "Check the access steps and lock status; codes can change (e.g. monthly building codes).",
            "Try a remote unlock or a fresh code (sent by SMS, never said); a broken handle or lock is a repair: dispatch_maintenance.",
            "If there is still no way in: urgent task for Property Management on call (locksmith); a move must be offered.",
            "Child locked inside or medical need: emergency services first.",
        ),
        allowed_actions=("remote_unlock_door", "reset_smart_lock_pin", "dispatch_maintenance"),   # a broken handle or lock
    ),
    "cleanliness_housekeeping": ResolutionPath(
        id="cleanliness_housekeeping", title="Cleanliness, linen and missing items", team="Guest Communication + cleaning partner",
        default_priority="P2_high", sla_minutes=120, auto_escalate=False,
        summary="Flat not clean, beds not made, too few towels, missing or broken items, items requested (cot, high chair).",
        agent_steps=(
            "Ask exactly what is missing or dirty (guests cannot send photos on this channel: never ask for them).",
            "Request the cleaning partner; never ask the guest to wait without saying until when.",
            "Give a time when it will be fixed, a place to wait if needed, and check the next guest is not affected.",
            "If it cannot be fixed: Guest Experience decides about a move or refund (task).",
        ),
        allowed_actions=("dispatch_housekeeping", "apply_goodwill_credit"),
    ),
    "utilities_maintenance": ResolutionPath(
        id="utilities_maintenance", title="Something does not work (heating, water, wifi, appliances)",
        team="Guest Communication + Property Management", default_priority="P2_high", sla_minutes=120, auto_escalate=False,
        summary="Heating, hot water, wifi, electricity, appliance, smoke detector, leak.",
        agent_steps=(
            "Find out what exactly fails, since when, what was tried, and who is affected (children, health, work).",
            "Check if it is only this flat or the building/provider (check_wider_problem, web_search).",
            "Try one documented safe fix together; never let guests touch central heating, gas or building wiring.",
            "Give interim relief now (heater, hotspot, café, laundromat, hot water elsewhere) and a time for the next update.",
            "Book the technician with dispatch_maintenance: the shared schedule returns who comes and when.",
        ),
        allowed_actions=("dispatch_maintenance", "apply_goodwill_credit"),
    ),
    "noise_neighbor_dispute": ResolutionPath(
        id="noise_neighbor_dispute", title="Noise, neighbours and house rules", team="Guest Communication + Property Management",
        default_priority="P2_high", sla_minutes=120, auto_escalate=False,
        summary="Noise from or against our guests, parties, complaints by building management, pets and house rules.",
        agent_steps=(
            "Listen to the guest's side without accusing; state the house rule plainly and kindly.",
            "Agree what happens tonight (quiet hours, number of people) and record it on the case.",
            "Task for Property Management to answer the building management or owner.",
        ),
        allowed_actions=("send_noise_alert",),
    ),
    "safety_emergency": ResolutionPath(
        id="safety_emergency", title="Danger or emergency", team="Property Management lead on duty",
        default_priority="P0_critical", sla_minutes=5, auto_escalate=True,
        summary="Gas smell, fire, smoke, flooding, break-in, medical emergency, exposed electrics.",
        agent_steps=(
            "Ask if anyone is in danger. If yes: leave the flat, call 112.",
            "Open a P0 case and hand the call to the Property Management lead on duty.",
        ),
        allowed_actions=(),
    ),
    "billing_refund_relocation": ResolutionPath(
        id="billing_refund_relocation", title="Compensation, refund, move or booking change",
        team="Guest Communication + Guest Experience / Central Ops", default_priority="P2_high", sla_minutes=120,
        auto_escalate=False,
        summary="Refund or compensation, move to another flat, extension, late check-out, early check-in, parking, invoices.",
        agent_steps=(
            "Fix first, compensate second. Check calendar, cleaning plan and alternatives before promising anything.",
            "Within your limit you may offer goodwill; above it Guest Experience decides (task). A review threat does not change the amount.",
            "A move needs a held flat (Central Ops) and Guest Experience approval; offer one honest option with a time.",
            "Tell the guest exactly when they will get the answer.",
        ),
        allowed_actions=("apply_goodwill_credit",),
    ),
    "general_inquiry": ResolutionPath(
        id="general_inquiry", title="Questions about the stay", team="Guest Communication",
        default_priority="P3_normal", sla_minutes=1440, auto_escalate=False,
        summary="Check-in, codes, wifi details, directions, house rules, local tips.",
        agent_steps=("Answer from the flat data; if unsure, check and call back with a time.",),
        allowed_actions=(),
    ),
}


def get_playbook(path_id: str) -> ResolutionPath:
    return PLAYBOOKS.get(path_id, PLAYBOOKS["general_inquiry"])


def serialize_playbooks() -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "title": p.title,
            "team": p.team,
            "default_priority": p.default_priority,
            "sla_minutes": p.sla_minutes,
            "auto_escalate": p.auto_escalate,
            "summary": p.summary,
            "agent_steps": list(p.agent_steps),
            "allowed_actions": list(p.allowed_actions),
        }
        for p in PLAYBOOKS.values()
    ]
