"""A sentence saying an action is done is never heard before the tool that does it (offline, scripted Live session).

The output transcription runs about a second ahead of the audio, so the hold catches the claim before its audio is
sent: the held text and audio go out once the tool result backs it, or are dropped when the model turn ends without
one (and Mia is told to act first). Replies without such a sentence are never delayed."""

from __future__ import annotations

import asyncio

import pytest

from app.live_agent import CLAIM_RE
from tests.test_live_guards import HENRIK, FakeEngine, make_ticket_system, session
from tests.test_voice_turns import AUDIO, DONE, ScriptedLive, heard, said, tool_call


@pytest.fixture
def ts(tmp_path, monkeypatch):
    return make_ticket_system(tmp_path, monkeypatch)


def voice_call(ts, script, unbacked=0.0):
    c = session(ts, HENRIK, mode="voice")
    c.engine = FakeEngine()
    c.engine.answer = {"unbacked_done": unbacked}
    c.session = ScriptedLive(c, script)
    c.decide = lambda clip: asyncio.sleep(0)
    return c


def shown(c):
    """What reached the guest's page, in order: caption text and tool events."""
    out = []
    for e in c.ws.sent:
        if e.get("type") == "transcript" and e.get("role") == "agent" and e.get("text"):
            out.append(e["text"])
        elif e.get("type") == "tool":
            out.append(f"<tool {e['name']}>")
    return out


@pytest.mark.parametrize("text", [
    "I've booked the technician for you.", "I have just sent you a new code.", "Your visit is booked for 10:30.",
    "Ich habe den Techniker gebucht.", "Der Techniker ist jetzt unterwegs.", "Zarezerwowałam technika na 10:30.",
    "Wysłałam nowy kod SMS-em.", "Technik jest już w drodze.", "J'ai réservé le technicien.", "I'm booking that now.",
])
def test_claims_are_recognised(text):
    assert CLAIM_RE.search(text)


@pytest.mark.parametrize("text", [
    "Shall I book the technician?", "I can send you a new code.", "Let me check the schedule.",
    "The technician comes at 10:30.", "Czy mam zarezerwować technika?", "Soll ich den Techniker buchen?",
])
def test_offers_and_facts_are_not_claims(text):
    assert not CLAIM_RE.search(text)


@pytest.mark.pack
def test_claim_before_the_tool_is_released_only_after_the_tool_result(ts):
    c = voice_call(ts, [heard("I cannot get into the flat"), said("Okay, Henrik. "), AUDIO, said("I've sent you the code"),
                        AUDIO, said(" by SMS."), AUDIO, tool_call("send_access_instructions", channel="sms"),
                        lambda: asyncio.sleep(0.2), said(" It is on its way."), AUDIO, DONE])
    asyncio.run(c.pump_gemini())
    out = shown(c)
    tool = out.index("<tool send_access_instructions>")
    claim = next(i for i, t in enumerate(out) if "sent you" in t)
    assert out[0].startswith("Okay, Henrik.") and claim > tool      # the greeting at once, the claim after the result
    assert c.ws.audio == 4 and c.session.client == []              # all audio went out, nothing to correct


def test_claim_without_any_tool_is_never_heard_and_mia_acts_first(ts):
    c = voice_call(ts, [heard("can someone come today"), said("Okay, Henrik. "), AUDIO,
                        said("I have booked a technician for 11:00."), AUDIO, DONE], unbacked=0.95)
    asyncio.run(c.pump_gemini())
    assert not any("booked" in t for t in shown(c))
    assert c.ws.audio == 1                                          # only the greeting's audio
    assert [t for r, t in c.transcript if r == "agent"] == ["Okay, Henrik."]
    sent = [t["parts"][0]["text"] for t, _ in c.session.client]
    assert len(sent) == 1 and "no tool has done it" in sent[0]


def test_a_statement_decision_1_does_not_rate_as_a_claim_is_released(ts):
    c = voice_call(ts, [heard("until when are we here"), said("Your stay is booked until Tuesday."), AUDIO, DONE],
                   unbacked=0.1)
    asyncio.run(c.pump_gemini())
    assert any("until Tuesday" in t for t in shown(c)) and c.ws.audio == 1 and c.session.client == []


def test_ordinary_replies_are_not_held(ts):
    c = session(ts, HENRIK, mode="voice")

    async def go():
        await c.emit("text", "The technician comes at 10:30. ")
        await c.emit("audio", (24000, b"\0" * 32))
        return shown(c), c.ws.audio

    out, audio = asyncio.run(go())
    assert out == ["The technician comes at 10:30. "] and audio == 1 and c.claim_buf is None


@pytest.mark.pack
def test_text_chat_holds_the_claim_sentence_only(ts):
    c = session(ts, HENRIK, mode="text")
    c.engine = FakeEngine()

    async def go():
        await c.emit("text", "Sure. I've reset your door code")
        before = list(shown(c))
        c.claim_tool_pending = True
        await c._run_calls([type("FC", (), {"id": "1", "name": "run_flat_action", "args": {"action": "reset_smart_lock_pin"}})()])
        await c.settle_claim()
        await c.emit("text", ", it works in two minutes. ")
        await c.emit("final", "")
        return before, shown(c)

    before, after = asyncio.run(go())
    assert before == ["Sure. "]                                     # the claim sentence waited for the tool
    assert after[-1].startswith("I've reset your door code") and "<tool run_flat_action>" in after



def test_a_held_claim_is_dropped_when_the_guest_talks_over_mia(ts):
    from tests.test_voice_turns import msg
    c = voice_call(ts, [heard("can someone come"), said("Okay. "), AUDIO, said("I have booked a technician"), AUDIO,
                        msg(interrupted=True), DONE], unbacked=0.95)
    asyncio.run(c.pump_gemini())
    assert not any("booked" in t for t in shown(c)) and c.ws.audio == 1
    assert [t for r, t in c.transcript if r == "agent"] == ["Okay."]
