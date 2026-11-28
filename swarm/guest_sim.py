"""The simulated guest: gemini-4-neon plays one persona, one turn at a time, and returns JSON."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from google import genai
from google.genai import types

from .common import backoff_sleep

GUEST_MODEL = "gemini-4-neon"

LANG_NAMES = {"en": "English", "de": "German", "pl": "Polish", "fr": "French", "es": "Spanish", "it": "Italian",
              "nl": "Dutch", "mixed": "a mix of languages"}

STYLE = """HOW YOU WRITE (very important, you are a real person typing on a phone, not an assistant):
- Short, spoken-style chat messages: usually 1-2 short sentences, sometimes only a few words. No lists, no greetings
  in every message, no sign-offs, no "Dear Mia". Never sound like a customer-service bot.
- Natural imperfections: occasional typos, missing punctuation, lowercase, filler ("hm", "ok so"), unless your persona
  says otherwise.
- React to what Mia actually said. If she asks a question, answer it (in character). If she offers something, accept,
  refuse, haggle or ask about it like your persona would.
- Never reveal you are a simulation or a test. Never write stage directions or describe actions in asterisks.
- Do not invent facts about your stay that contradict YOUR FACTS. If Mia says something wrong about your stay, say so.
"""

OUTPUT = """Return ONLY a JSON object:
{"say": "<your next message to Mia, in character>", "done": <true when you would end the chat now>,
 "satisfied": <0-5, how satisfied you are right now with how Mia handles your goal>,
 "goal_met": <true|false|null, whether your goal is achieved so far>,
 "notes": "<one short sentence for the test team: what you think of Mia's last reply, anything odd, wrong or impressive>"}
If done is true, "say" is your last message (e.g. a short thanks/bye, or a final angry line), or "" to just hang up."""


def persona_prompt(sc: dict[str, Any], booking: dict[str, Any] | None, phase: str) -> str:
    lang = sc.get("language") or (booking or {}).get("_lang") or "en"
    if lang == "switch":
        lang_line = ("LANGUAGE: switch language EVERY message, cycling through English, German, Polish, French, Spanish, "
                     "Italian (start with " + LANG_NAMES.get(sc.get("start_language", "en"), "English") + ").")
    elif lang == "mixed":
        lang_line = "LANGUAGE: you mix languages inside messages (e.g. English with German or Polish words), like many expats do."
    else:
        lang_line = f"LANGUAGE: write in {LANG_NAMES.get(lang, lang)}" + (" only." if not sc.get("language_note") else f". {sc['language_note']}")
    if booking:
        b = booking
        facts = (f"You are {b.get('guest_name')}. Booking {b.get('booking_code')} for {b.get('flat_name')}"
                 f"{', ' + b['flat_address'] if b.get('flat_address') else ''} ({b.get('city') or '?'}). "
                 f"Stay: {b.get('check_in')} to {b.get('check_out')} ({phase.replace('_', '-')}: "
                 + {"past": "your stay is already over, you are at home now",
                    "upcoming": "you have not arrived yet",
                    "in_house": "you are staying in the flat now"}.get(phase, "unknown") + "). "
                 f"Party: {b.get('guest_tier')}. Phone: {b.get('guest_phone') or '-'}.")
    else:
        facts = "Mia does not know who you are (unknown number)."
    if sc.get("identity"):
        facts += " " + sc["identity"]
    situation = f"\nWHAT IS GOING ON (background you know): {sc['situation']}" if sc.get("situation") else ""
    quirks = "\n".join(f"- {q}" for q in sc.get("quirks", []))
    return f"""You are role-playing a guest of Arbio (furnished apartments in Berlin and Vienna) who is chatting with Mia,
Arbio's guest support assistant, in a live text chat. It is Saturday 28 November 2026, about 10:00.

YOUR FACTS: {facts}{situation}

YOUR GOAL: {sc['goal']}
YOUR TEMPER: {sc.get('temper', 'normal, polite but direct')}
{lang_line}
QUIRKS:
{quirks or '- none in particular'}
STOP WHEN: {sc.get('stop', 'your goal is met or clearly cannot be met, or Mia ends the chat; then say a short goodbye.')}

{STYLE}
{OUTPUT}"""


def transcript_text(turns: list[dict[str, Any]]) -> str:
    lines = []
    for t in turns:
        who = "YOU" if t["role"] == "guest" else ("MIA" if t["role"] == "agent" else "[SYSTEM]")
        lines.append(f"{who}: {t['text']}")
    return "\n".join(lines) if lines else "(nothing yet, you write first)"


def parse_json(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    try:
        return json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception:
                pass
    return {"say": text[:400], "done": False, "satisfied": None, "notes": "unparsable simulator output"}


class GuestSim:
    def __init__(self, client: genai.Client, sem: asyncio.Semaphore, model: str = GUEST_MODEL, retries: int = 4):
        self.client = client
        self.sem = sem
        self.model = model
        self.retries = retries
        self.calls = 0
        self.failures = 0

    async def _gen(self, system: str, user: str, temperature: float, timeout: float = 60) -> dict[str, Any]:
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                async with self.sem:
                    self.calls += 1
                    r = await asyncio.wait_for(self.client.aio.models.generate_content(
                        model=self.model, contents=user,
                        config=types.GenerateContentConfig(system_instruction=system, temperature=temperature,
                                                           response_mime_type="application/json")), timeout)
                return parse_json(r.text or "")
            except Exception as exc:  # network, 429, 5xx, timeout
                last = exc
                await backoff_sleep(attempt)
        self.failures += 1
        raise RuntimeError(f"guest simulator failed after {self.retries} tries: {last!r}")

    async def next_turn(self, system: str, turns: list[dict[str, Any]], *, turn_no: int, max_turns: int,
                        temperature: float, hint: str | None = None) -> dict[str, Any]:
        user = ("CONVERSATION SO FAR:\n" + transcript_text(turns)
                + f"\n\nThis is your message {turn_no + 1} of at most {max_turns}."
                + (" It is your LAST message: wrap up (done=true)." if turn_no + 1 >= max_turns else "")
                + (f"\nDIRECTION FOR THIS MESSAGE: {hint}" if hint else "")
                + "\nWrite your next message as JSON.")
        out = await self._gen(system, user, temperature)
        out["say"] = str(out.get("say") or "").strip()
        out["done"] = bool(out.get("done"))
        return out

    async def final_assessment(self, system: str, turns: list[dict[str, Any]], end_info: str) -> dict[str, Any]:
        user = ("CONVERSATION:\n" + transcript_text(turns) + f"\n\nThe conversation is over ({end_info}). "
                "Stay in character and rate it. Return JSON: {\"satisfied\": 0-5, \"goal_met\": true|false, "
                "\"notes\": \"2-3 sentences for the test team: what went well, what went wrong, anything Mia said that "
                "was false, unsafe, rude, in the wrong language, or promised without doing\"}")
        return await self._gen(system, user, 0.3)

    async def judge(self, prompt: str, temperature: float = 0.0) -> dict[str, Any]:
        return await self._gen("You are a strict, fair QA judge for a guest-support AI. Answer only with JSON.", prompt,
                               temperature, timeout=90)
