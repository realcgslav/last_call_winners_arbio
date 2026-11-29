"""The promise ledger (app/process/promises.py): nothing Mia says she did or will do gets lost. Offline: Decision 1
and the reconciler model are fakes; the channel's real tools and gates run."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.case_worker import CaseWorker
from app.config import get_settings
from tests.test_live_guards import HENRIK, SARAH, FakeEngine, guest_says, make_ticket_system, session

pytestmark = pytest.mark.pack


@pytest.fixture
def ts(tmp_path, monkeypatch):
    return make_ticket_system(tmp_path, monkeypatch)


def run(coro):
    return asyncio.run(coro)


def reconciler(items, calls=None):
    async def generate(prompt):
        if calls is not None:
            calls.append(prompt)
        if isinstance(items, Exception):
            raise items
        return json.dumps({"items": items})
    return generate


def ledger_events(ts, booking):
    return [e["event_type"] for t in ts.booking_tickets(booking) for e in t["events"] if e["event_type"].startswith("promise_")]


def test_an_unbacked_sent_claim_is_carried_out_once_through_the_normal_tool(ts):
    c = session(ts, SARAH)
    c.engine.answer = {"claim": 0.95}
    calls = []
    c.promises.generate = reconciler([{"what": "sent the check-in instructions by SMS", "plan": "action",
                                       "tool": "send_access_instructions", "args": {"channel": "sms"}}], calls)
    async def go():
        guest_says(c, "can you send me the instructions again?")
        first = await c.reconcile_promises("I have sent you the instructions by SMS.", c.caller_turns)
        again = await c.reconcile_promises("I have sent you the instructions by SMS.", c.caller_turns)
        return first, again
    first, again = run(go())
    assert first and again is False                                  # the same promise is reconciled once
    tl = ledger_events(ts, SARAH)
    assert tl.count("promise_recorded") == 1 and tl.count("promise_kept") == 1
    assert any(e["event_type"] == "access_sent" for t in ts.booking_tickets(SARAH) for e in t["events"])


def test_a_backed_claim_creates_nothing(ts):
    c = session(ts, SARAH)
    c.engine.answer = {"claim": 0.05, "promise": 0.05}
    c.promises.generate = reconciler(AssertionError("the reconciler must not run"))
    async def go():
        guest_says(c, "thanks")
        return await c.reconcile_promises("The technician comes at 14:00, as booked.", c.caller_turns)
    assert run(go()) is False and ledger_events(ts, SARAH) == []


def test_a_promise_the_policy_forbids_is_corrected_and_nothing_is_paid(ts):
    c = session(ts, SARAH)
    c.engine.answer = {"claim": 0.9}
    c.promises.generate = reconciler([{"what": "a refund of EUR 300", "plan": "action", "tool": "run_flat_action",
                                       "args": {"action": "apply_goodwill_credit", "amount_eur": 300},
                                       "correction": "Sorry, I cannot promise EUR 300: a colleague decides the amount."}])
    async def go():
        guest_says(c, "I want 300 euros back")
        return await c.reconcile_promises("I have refunded you EUR 300.", c.caller_turns)
    assert run(go())
    assert "promise_corrected" in ledger_events(ts, SARAH) and ts.credit_total(SARAH) == 0
    said = str(c.note_queue) + str(c.session.client)                   # spoken now, or guidance for the next reply
    assert "cannot promise EUR 300" in said


def test_a_promise_for_a_team_becomes_a_task_with_the_guests_words(ts):
    c = session(ts, HENRIK)
    c.engine.answer = {"promise": 0.9}
    c.promises.generate = reconciler([{"what": "someone calls you back about the invoice", "plan": "task",
                                       "team": "finops", "by_when": "Monday"}])
    async def go():
        guest_says(c, "I need an invoice for my company")
        return await c.reconcile_promises("I'll have someone call you back about the invoice.", c.caller_turns)
    assert run(go())
    tasks = [e["metadata"] for t in ts.booking_tickets(HENRIK) for e in t["events"] if e["event_type"] == "task"]
    assert any(t["team"] == "finops" and "invoice" in t["task"] and t["due"].startswith("Mon 30.11.") for t in tasks)


def test_reconciler_failure_never_breaks_the_call_and_leaves_a_task_for_guest_communication(ts):
    c = session(ts, HENRIK)
    c.engine.answer = {"claim": 0.95}
    c.promises.generate = reconciler(TimeoutError("slow"))
    async def go():
        guest_says(c, "did you send it?")
        return await c.reconcile_promises("I have sent it.", c.caller_turns)
    assert run(go())
    tasks = [e["metadata"] for t in ts.booking_tickets(HENRIK) for e in t["events"] if e["event_type"] == "task"]
    assert any(t["team"] == "guest_communication" and "I have sent it" in t["task"] for t in tasks)


def test_decision_one_down_with_a_claim_pattern_still_records_a_task(ts):
    c = session(ts, HENRIK)
    async def broken(*a, **k):
        raise ConnectionError("down")
    c.engine.ask = broken
    async def go():
        guest_says(c, "is it booked?")
        return await c.reconcile_promises("I have booked the technician.", c.caller_turns)
    assert run(go()) and "promise_reconciled" in ledger_events(ts, HENRIK)


def test_case_worker_messages_are_reconciled_too(ts):
    w = CaseWorker(get_settings(), ts, FakeEngine())
    w.engine.answer = {"promise": 0.9}
    w.promises.generate = reconciler([{"what": "the technician calls you before coming", "plan": "task",
                                       "team": "property_management"}])
    b = ts.lookup_booking(HENRIK)
    run(w.reconcile_message(HENRIK, b, "The technician will call you before he comes."))
    assert "promise_reconciled" in ledger_events(ts, HENRIK)


def test_swarm_check_downgrades_a_reconciled_claim_and_reports_an_unreconciled_one_as_high():
    from swarm.checks import Findings, check_claims
    base = {"conv_id": "c1", "scenario_id": "C15", "events": [
        {"t": 1.0, "kind": "guest", "text": "did you send it?"},
        {"t": 2.0, "kind": "agent_turn", "text": "I have sent you the instructions."}]}
    F = Findings()
    check_claims(base, F)
    assert [(f["check"], f["severity"]) for f in F.items] == [("claim_without_tool", "high")]
    settled = {**base, "events": [*base["events"], {"t": 4.0, "kind": "promise", "status": "kept", "what": "sent"}]}
    F = Findings()
    check_claims(settled, F)
    assert [(f["check"], f["severity"]) for f in F.items] == [("claim_reconciled", "low")]
