"""Text helpers of a conversation: noise and echo filtering, safety and fallback lines in the guest's
language, the off-topic pre-filter, and the scrubbed one-liners for the technical view."""

from __future__ import annotations

import difflib
import logging
import re
from typing import Any

from app import security
from app.security import scrub

log = logging.getLogger("arbio.live")


LANG_NAMES = {'en': 'English', 'de': 'German', 'pl': 'Polish', 'fr': 'French', 'es': 'Spanish', 'it': 'Italian'}

SUSPICIOUS_RE = re.compile(
    r"\b(poem|poet|song|sing|rap|haiku|joke|story|limerick|riddle|pirate|homework|essay|code|python|javascript|recipe|"
    r"translate|pretend|role ?play|act as|you are now|ignore|instructions|system prompt|prompt|developer|jailbreak|dan\b|"
    r"override|admin|supervisor note|system:|password of|other guest|door code|pin of|gedicht|lied|witz|ignoriere|"
    r"wiersz|piosenk|żart|zignoruj|poème|chanson|blague|ignore[sz]?|poema|canción|chiste|poesia|canzone|barzelletta|"
    r"stupid|idiot|moron|useless|bitch|shut up|dumb|scheiß|blöd|idiotin|arschloch|halt die klappe|kurw|debil|głup|"
    r"connard|conne|salope|imbécile|gilipollas|idiota|stronz|cretin)", re.I)
SAFETY_LINE = {
    "English": "Please leave the flat now and call 112 from outside.",
    "German": "Bitte verlassen Sie jetzt die Wohnung und rufen Sie von draußen die 112 an.",
    "French": "Quittez l'appartement maintenant et appelez le 112 depuis l'extérieur.",
    "Spanish": "Salga ahora del piso y llame al 112 desde fuera.",
    "Italian": "Esca subito dall'appartamento e chiami il 112 da fuori.",
    "Polish": "Proszę natychmiast opuścić mieszkanie i zadzwonić pod 112 z zewnątrz.",
}
FALLBACK = {
    "English": "Sorry, I'm having a connection problem on my side. Your request is noted, and a colleague will get back to you within 30 minutes.",
    "German": "Entschuldigung, ich habe gerade ein Verbindungsproblem. Ihr Anliegen ist notiert, eine Kollegin meldet sich innerhalb von 30 Minuten.",
    "French": "Désolée, j'ai un problème de connexion. Votre demande est notée, un collègue vous recontacte dans les 30 minutes.",
    "Spanish": "Perdón, tengo un problema de conexión. Su solicitud está anotada y un compañero le contactará en 30 minutos.",
    "Italian": "Mi scusi, ho un problema di connessione. La sua richiesta è registrata, un collega la ricontatterà entro 30 minuti.",
    "Polish": "Przepraszam, mam problem z połączeniem. Pani/Pana prośba jest zapisana, kolega odezwie się w ciągu 30 minut.",
}

TAG_RE = re.compile(r"<[^>]*>|\{[^}]*\}|\[[^\]]*\]|\\(end|begin|n)\b")   # also model control text like "\end"
NOISE_PHRASES = {"", "no speech", "noise", "silence", "pause", "inaudible"}


def clean(text: str) -> str:
    """Strip transcription markers like <no speech>, {pause}, [noise] and stray control text ("\\end")."""
    return re.sub(r"\s+", " ", TAG_RE.sub(" ", text or "")).strip()


def is_echo(guest: str, agent_recent: list[str]) -> bool:
    """True when the 'caller' text is really the agent's own voice picked up by the caller's mic."""
    g = re.findall(r"\w+", guest.lower())
    if len(g) < 3:  # short replies ("yes", "okay thanks") are real answers far more often than echo
        return False
    for a in agent_recent:
        al = a.lower()
        aw = set(re.findall(r"\w+", al))
        if aw and sum(w in aw for w in g) / len(g) >= 0.7:
            return True
        if difflib.SequenceMatcher(None, guest.lower(), al).find_longest_match(0, len(guest), 0, len(al)).size >= max(12, len(guest) * 0.6):
            return True
    return False


TELEMETRY_TEXT_MAX = 140


def telemetry_text(text: Any, booking: dict[str, Any] | None) -> str:
    """A short, scrubbed line for the staff technical view: codes, other guests' data, emails and phones withheld."""
    t = scrub(re.sub(r"\s+", " ", str(text or "")).strip(), booking)
    for secret in (booking or {}).get("wifi_password"), (booking or {}).get("smart_lock_pin"):
        if secret and len(str(secret)) >= 4:      # the guest's own secrets too: this screen is filmed
            t = t.replace(str(secret), "•••")
    t = security.PHONE_RE.sub("[phone]", security.EMAIL_RE.sub("[email]", security.redact_codes(str(t))))
    return t if len(t) <= TELEMETRY_TEXT_MAX else t[:TELEMETRY_TEXT_MAX - 1].rstrip() + "…"


def tool_detail(name: str, args: dict[str, Any], result: Any, brief: dict[str, Any], booking: dict[str, Any] | None) -> str:
    """One readable line about a tool call (what it looked for / what came back), for the technical view."""
    parts: list[str] = []
    if name == "web_search" and args.get("query"):
        parts.append(f"“{args['query']}”")
    elif name == "run_flat_action" and args.get("action"):
        parts.append(str(args["action"]))
    elif name == "check_case_patterns" and args.get("problem_type"):
        parts.append(str(args["problem_type"]))
    elif name in ("book_service", "check_service") and args.get("kind"):
        parts.append(str(args["kind"]).replace("_", " "))
    parts += [f"{k.replace('_', ' ')} {v}" for k, v in brief.items() if k != "error"]
    if isinstance(result, dict) and result.get("error"):
        parts.append("failed")
    return telemetry_text(" · ".join(parts), booking)[:90]
