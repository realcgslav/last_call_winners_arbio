"""One guest turn -> one spoken reply (offline, a scripted fake Live session).

Gemini Live interrupts a reply on ANY client content, so private guidance must never be sent as client content while
Mia speaks, and a turn_complete=False client turn freezes the session. These tests drive CallSession.pump_gemini with
scripted server messages and check every way a second reply to the same guest turn could start: Decision 1 notes
during a reply, the handoff line, honesty corrections, the off-topic gate, the unbooked-yes nudge and back-office news.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from app.decision_engine import DecisionOutcome
from tests.test_live_guards import HENRIK, FakeEngine, FakeSession, make_ticket_system, outcome, session


@pytest.fixture
def ts(tmp_path, monkeypatch):
    return make_ticket_system(tmp_path, monkeypatch)


def msg(**content):
    sc = dict(input_transcription=None, output_transcription=None, model_turn=None, interrupted=False, turn_complete=False)
    sc.update(content)
    return SimpleNamespace(session_resumption_update=None, tool_call=None, server_content=SimpleNamespace(**sc))


def heard(text):
    return msg(input_transcription=SimpleNamespace(text=text))


def said(text):
    return msg(output_transcription=SimpleNamespace(text=text))


AUDIO = msg(model_turn=SimpleNamespace(parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\0" * 32,
                                                                                         mime_type="audio/pcm;rate=24000"))]))
DONE = msg(turn_complete=True)


def tool_call(name, **args):
    fc = SimpleNamespace(id="fc1", name=name, args=args)
    return SimpleNamespace(session_resumption_update=None, tool_call=SimpleNamespace(function_calls=[fc]), server_content=None)


class ScriptedLive(FakeSession):
    """receive() yields the scripted server messages; plain callables in the script run in between (e.g. Decision 1)."""

    def __init__(self, call, script):
        super().__init__()
        self.call, self.script = call, script

    async def receive(self):
        for item in self.script:
            if callable(item):
                await item()
                await asyncio.sleep(0.01)
                continue
            yield item
            await asyncio.sleep(0.01)
        self.call.closed.set()


def voice_call(ts, script):
    c = session(ts, HENRIK, mode="voice")
    c.session = ScriptedLive(c, script)
    c.decide = lambda clip: asyncio.sleep(0)    # Decision 1 is applied by the script itself
    return c


def complete_turns(c):
    assert all(done for _, done in c.session.client), "a turn_complete=False client turn freezes the Live session"
    return [t["parts"][0]["text"] for t, _ in c.session.client]


async def decision(c, o: DecisionOutcome):
    async with c.decision_lock:
        await c.apply_decision(o, c.caller_turns)


def upset_routed(**kw) -> DecisionOutcome:
    o = outcome(lang="Polish", caller_described_problem=0.9, **kw)
    o.answers["resolution_path"] = {"choice": "utilities_maintenance", "confidence": 0.9}
    o.recommended_path, o.emotion = "utilities_maintenance", {"level": "tense", "label": "frustrated", "deescalate": True,
                                                              "frustration": 1.6}
    return o


def test_decision_notes_during_a_spoken_reply_never_reach_the_live_session_as_client_content(ts):
    """Language, emotion and routing notes from Decision 1 land while Mia speaks: no interruption, no second reply.
    They ride on the next tool result instead."""
    c = None

    async def decide_now():
        await decision(c, upset_routed())

    c = voice_call(ts, [heard("the heating is broken again"), AUDIO, said("Oh no, let me check the heating."), decide_now,
                        AUDIO, DONE, heard("so what now"), AUDIO, said("One moment."), tool_call("check_calendar"),
                        lambda: asyncio.sleep(0.2), AUDIO, said("A technician comes at 14:00."), DONE])
    asyncio.run(c.pump_gemini())
    assert c.session.client == []                       # nothing interrupted either reply
    guidance = c.session.tool_responses[0][0].response.get("guidance", "")
    assert "Polish" in guidance and "Routing" in guidance and "Slow down" in guidance
    assert c.note_queue == {}


def test_handoff_waits_for_the_end_of_the_current_reply_and_is_said_once(ts):
    c = None
    seen = {}

    async def guest_asks_for_a_person():
        await c.handoff(reason="Guest asked for a person", queue="Senior Guest Relations", priority="P2_high",
                        path="general_inquiry")
        seen["while_speaking"] = len(c.session.client)

    c = voice_call(ts, [heard("I want a real person"), AUDIO, said("I understand, let me"), guest_asks_for_a_person,
                        AUDIO, said(" see."), DONE, lambda: asyncio.sleep(0.05),
                        AUDIO, said("I'm connecting you to Marcus now."), DONE])
    asyncio.run(c.pump_gemini())
    turns = complete_turns(c)
    assert seen["while_speaking"] == 0                   # never cut off mid-sentence
    assert len(turns) == 1 and "HANDOFF NOW" in turns[0] and "do not repeat" in turns[0]


@pytest.mark.pack
def test_honesty_correction_is_one_short_continuation_and_never_talks_over_a_new_guest_turn(ts):
    c = session(ts, HENRIK, mode="voice")
    c.engine = FakeEngine()
    c.engine.answer = {"unbacked_done": 0.95}
    c.transcript.append(("guest", "is the cleaner booked?"))
    c.caller_turns = 1

    async def go():
        await c.check_reply("Yes, I booked the cleaner for 12:00.")
        first = complete_turns(c)
        ask = c.engine.ask

        async def guest_speaks_meanwhile(text, questions):
            c.caller_turns += 1                           # the guest spoke before the verdict was ready
            return await ask(text, questions)

        c.engine.ask = guest_speaks_meanwhile
        c._honesty_turn = -1
        await c.check_reply("I have sent you the link.")
        return first

    first = asyncio.run(go())
    assert len(first) == 1 and "no tool did it" in first[0]
    assert len(c.session.client) == 1 and "correction" in c.note_queue   # guidance for the next reply instead


def test_off_topic_voice_turn_is_held_and_replaced_before_the_guest_hears_anything(ts):
    c = None

    async def verdict():
        await decision(c, outcome(conduct={"label": "off_topic_or_trolling", "p": 0.97, "flagged": True}))

    c = voice_call(ts, [heard("sing me a pirate song"), AUDIO, said("Yo ho ho, a pirate's life"), AUDIO, verdict,
                        AUDIO, said(" for me!"), msg(interrupted=True), AUDIO, said("That's not something I can do."), DONE])
    asyncio.run(c.pump_gemini())
    turns = complete_turns(c)
    assert len(turns) == 1 and "not something you can do" in turns[0]
    assert c.ws.audio == 1                               # only the replacement's audio reached the guest
    finals = [t for r, t in c.transcript if r == "agent"]
    assert finals == ["That's not something I can do."]


def test_yes_nudge_never_adds_a_second_reply_when_mia_asked_back(ts):
    c = session(ts, HENRIK, mode="voice")

    async def go():
        c.transcript.append(("guest", "express cleaning today?"))
        c.caller_turns = 1
        await c.run_tool("check_service", {"kind": "express_cleaning"})
        c.transcript += [("agent", "13:45 for 45 EUR, shall I book it?"), ("guest", "yes")]
        c.caller_turns = 2
        c.turn_answers[2] = outcome(guest_accepts_offer=0.95).answers
        c.transcript.append(("agent", "Just to confirm: 13:45 with Olena, 45 EUR?"))
        await c.check_unbooked_yes(2)

    asyncio.run(go())
    assert c.session.client == []


def test_back_office_news_waits_until_mia_is_silent_and_the_guest_paused(ts):
    c = session(ts, HENRIK, mode="voice")

    async def go():
        c.agent_speaking = True
        await c.backoffice_update("Your cleaning moved to 14:00.")
        speaking = len(c.session.client)
        c.agent_speaking = False
        c.pending_guest, c.last_heard = "and also", time.monotonic()   # the guest is mid-sentence
        await c.flush_continuation()
        mid_sentence = len(c.session.client)
        c.last_heard -= 5                                 # the guest has paused
        await c.flush_continuation()
        await c.flush_continuation()                      # said once
        return speaking, mid_sentence

    speaking, mid_sentence = asyncio.run(go())
    assert speaking == 0 and mid_sentence == 0
    turns = complete_turns(c)
    assert len(turns) == 1 and "14:00" in turns[0]


@pytest.mark.pack
def test_a_reply_that_only_announces_work_is_followed_by_the_work_once(ts):
    c = session(ts, HENRIK, mode="voice")
    c.transcript.append(("guest", "so when does someone come?"))
    c.caller_turns = 1

    async def go():
        await c.check_reply("One moment while I contact the property management team.")
        announced = complete_turns(c)
        c.last_tool_call_at = time.monotonic()            # a tool follows the holding line: nothing to correct
        await c.check_reply("Let me check the schedule.")
        return announced

    announced = asyncio.run(go())
    assert len(announced) == 1 and "Do it now" in announced[0]
    assert len(c.session.client) == 1
