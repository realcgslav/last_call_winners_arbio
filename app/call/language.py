"""Sticky language: an explicit request locks it, otherwise a switch needs two confident turns in a row."""

from __future__ import annotations

import logging
import re

from app import lang as langdet
from app.call.text import LANG_NAMES

log = logging.getLogger("arbio.live")


class LanguageMixin:
    """CallSession methods that decide which language Mia speaks."""

    EXPLICIT_LANG_RE = {
        "Polish": r"(po polsku|mów(ić)? po polsku|polski|polish)", "German": r"(auf deutsch|deutsch( bitte| sprechen)|german)",
        "English": r"(in english|speak english|english,? please|auf englisch|po angielsku|en anglais)",
        "French": r"(en français|parle[rz]? français|in french)", "Spanish": r"(en español|habla[r]? español|in spanish)",
        "Italian": r"(in italiano|parla[re]? italiano|in italian)",
    }

    def language_established(self) -> bool:
        return self.lang_locked or (len(self.lang_votes) >= 2 and self.lang_votes[-1] == self.lang_votes[-2] == self.guest_language)

    def consider_language(self, detected: str | None, conf: float, text: str, turn: int) -> bool:
        """Sticky language. Switch on an explicit request ("mów po polsku"), on the first message (the booking's
        language is only a guess), or after TWO consecutive confident turns in the new language once one is
        established; one odd (e.g. misheard) turn never switches. Returns True when Mia's language changed."""
        if self.guest_language is None and self.booking:
            m = re.search(r"lang (\w+)", self.booking.get("guest_tier") or "")
            self.guest_language = LANG_NAMES.get(m.group(1) if m else "", "English")
        for lang_name, rx in self.EXPLICIT_LANG_RE.items():
            if re.search(rx, text or "", re.I) and re.search(r"(speak|talk|mów|sprech|parl|habl|rozmaw|please|bitte|proszę|svp|por favor|po |in |en |auf )", text, re.I):
                self.lang_locked = True
                self.lang_votes = [lang_name, lang_name]
                if lang_name != self.guest_language:
                    self.guest_language = lang_name
                    return True
                return False
        words = len(re.findall(r"\w+", text or ""))
        if not detected or detected == "Other" or words < 2:
            return False
        confident = conf >= (0.5 if turn <= 1 else 0.7) and words >= (2 if turn <= 1 else 3)
        if not confident:
            return False
        if self.votes_turn != turn:
            self.votes_turn = turn
            self.lang_votes.append(detected)
        if detected == self.guest_language or self.lang_locked:
            return False
        prev = self.lang_votes[:-1]
        established = len(prev) >= 2 and prev[-1] == prev[-2] == self.guest_language
        if established and not (len(self.lang_votes) >= 2 and self.lang_votes[-1] == self.lang_votes[-2] == detected):
            return False   # one differing turn after two in the established language: probably misheard
        self.guest_language = detected
        return True

    def language_switch(self, text: str) -> str | None:
        """A typed message clearly in another language than the one Mia speaks: switch before she answers. Called before
        the message is counted as a turn (it votes for the turn it is about to become)."""
        if len(re.findall(r"\w+", text)) < 4:
            return None
        got = langdet.name_of(text, 0.7)
        before = self.guest_language
        if got and got in LANG_NAMES.values() and self.consider_language(got, 0.9, text, self.caller_turns + 1) \
                and self.guest_language != before:
            return self.guest_language
        return None
