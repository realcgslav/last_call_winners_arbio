"""Tiny offline language guess (stop words + letters) for en/de/pl/fr/es/it/nl. Used to check that one reply is in
one language, the guest's, before it reaches the guest (Decision 1 gives the real verdict a moment later)."""

from __future__ import annotations

import re

NAMES = {"en": "English", "de": "German", "pl": "Polish", "fr": "French", "es": "Spanish", "it": "Italian", "nl": "Dutch"}
CODES = {v: k for k, v in NAMES.items()}

_STOP = {
    "en": ("the and you is are to of it that this for with have was not can my please what when we our your will i i'm "
           "don't thanks thank hi hello there just would could hey yes no ok need want help get now today shut up stupid "
           "useless dumb bot room towels clean cleaning door code booking flat apartment heating broken").split(),
    "de": "und der die das ist nicht ich wir sie es ein eine mit für auf bitte danke hallo können kann ihr unser unsere haben habe noch auch wie was wann heute uhr gerne schon".split(),
    "pl": "i nie jest się to na że w z do co jak mi mnie jestem czy proszę dziękuję dzień dobry mamy nas już tak ale bo może możemy pan pani".split(),
    "fr": "le la les et est pas je nous vous il elle une un des du pour avec sur bonjour merci oui ce que qui c'est dans mais on peut très".split(),
    "es": "el la los las y es no yo nosotros usted una un por para con hola gracias que qué está estamos pero muy podemos puedo como sí hay".split(),
    "it": "il lo la gli le e è non io noi lei una un per con ciao grazie che sono siamo ma molto possiamo posso come sì c'è della buongiorno".split(),
    "nl": "de het een en is niet ik wij jij u met voor op dank hallo kunnen kan ons onze hebben ook wat wanneer vandaag".split(),
}
_CHARS = {"pl": "ąćęłńśźż", "de": "äöüß", "fr": "àâçéèêëîïôûùœ", "es": "ñ¿¡áíóú", "it": "àèéìòù"}


def detect(text: str) -> tuple[str, float]:
    """(code, confidence 0..1); 'und' when too short or no signal."""
    t = (text or "").lower()
    words = re.findall(r"[a-zà-ÿąćęłńśźżß']+", t)
    if len(words) < 3:
        return "und", 0.0
    scores = {k: 0.0 for k in _STOP}
    for w in words:
        for k, sw in _STOP.items():
            if w in sw:
                scores[k] += 1
    for k, chars in _CHARS.items():
        scores[k] += 0.6 * sum(t.count(c) for c in chars)
    best = max(scores, key=scores.get)
    total = sum(scores.values()) or 1
    if scores[best] < 1.5:
        return "und", 0.0
    return best, round(scores[best] / total, 2)


def name_of(text: str, min_conf: float = 0.6) -> str | None:
    code, conf = detect(text)
    return NAMES.get(code) if code != "und" and conf >= min_conf else None
