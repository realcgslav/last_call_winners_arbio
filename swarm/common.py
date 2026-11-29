"""Shared plumbing for the swarm harness: endpoints/auth, data, language detection, small helpers.

Auth is deliberately pluggable. Everything that talks to the server goes through `Endpoint`:
  - Endpoint.call_ws(booking, ...)   -> (url, headers) for /ws/call
  - Endpoint.ops_ws()                -> (url, headers) for /ws/ops
  - Endpoint.rest_headers(booking)   -> headers for REST (staff token, plus guest token when a booking is given)
  - Endpoint.guest_params(booking)   -> extra query params for guest-scoped requests (signed link / token)
When the server adds signed guest links and a staff token, only this file (or CLI flags/env vars) needs to change.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import shlex
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SWARM_DIR = Path(__file__).resolve().parent
REPO_DIR = SWARM_DIR.parent
SNAPSHOT_DATE = "2026-11-28"


# ---------------------------------------------------------------- env / keys

ENV_FILE = REPO_DIR / ".env"
BOOKING_RE = re.compile(r"[A-Za-z0-9-]{3,64}")   # rsv-..., ARB-2026-...: the only text put into a token command


def load_env() -> dict[str, str]:
    """Minimal reader of the repository's own .env (a fixed path; no printing, no copying of values)."""
    out: dict[str, str] = {}
    if ENV_FILE.is_file():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def gemini_key() -> str:
    return os.getenv("GEMINI_API_KEY") or load_env().get("GEMINI_API_KEY", "")


# ---------------------------------------------------------------- endpoint + auth

@dataclass
class Endpoint:
    base_url: str = "http://127.0.0.1:8000"
    staff_token: str | None = None                  # REST + /ws/ops (env SWARM_STAFF_TOKEN)
    staff_header: str = "Authorization"             # header name; value "Bearer <token>" for Authorization
    guest_token_cmd: str | None = None              # command line, "{booking}" is substituted; prints a token or a query string
    guest_token_param: str = "token"                # query param name used when the cmd prints a bare token
    call_auth: str = "auto"                          # auto|staff|guest: who opens /ws/call (auto = staff when a staff token is set)
    _guest_cache: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_args(cls, base_url: str, staff_token: str | None = None, guest_token_cmd: str | None = None,
                  guest_token_param: str | None = None, staff_header: str | None = None,
                  call_auth: str | None = None) -> Endpoint:
        return cls(base_url=base_url.rstrip("/"),
                   staff_token=staff_token or os.getenv("SWARM_STAFF_TOKEN") or None,
                   staff_header=staff_header or os.getenv("SWARM_STAFF_HEADER") or "Authorization",
                   guest_token_cmd=guest_token_cmd or os.getenv("SWARM_GUEST_TOKEN_CMD") or None,
                   guest_token_param=guest_token_param or os.getenv("SWARM_GUEST_TOKEN_PARAM") or "token",
                   call_auth=call_auth or os.getenv("SWARM_CALL_AUTH") or "auto")

    @property
    def ws_base(self) -> str:
        u = urllib.parse.urlsplit(self.base_url)
        scheme = "wss" if u.scheme == "https" else "ws"
        return urllib.parse.urlunsplit((scheme, u.netloc, u.path.rstrip("/"), "", ""))

    def guest_params(self, booking: str | None) -> dict[str, str]:
        """Extra query params proving the caller is this guest (signed link). Empty when no auth is configured.
        The command may print either a bare token (sent as ?<guest_token_param>=...) or a query string 'a=1&b=2'
        or a full URL whose query string is used."""
        if not booking or not self.guest_token_cmd:
            return {}
        if booking not in self._guest_cache:
            self._guest_cache[booking] = self._run_token_cmd(booking)
        out = self._guest_cache[booking]
        if not out:
            return {}
        if "://" in out:
            out = urllib.parse.urlsplit(out).query
        if "=" in out:
            return {k: v for k, v in urllib.parse.parse_qsl(out)}
        return {self.guest_token_param: out}

    def _run_token_cmd(self, booking: str) -> str:
        """Runs the operator's token command without a shell: it is split into arguments once, and the booking id
        (checked against BOOKING_RE) only ever replaces {booking} inside an argument, so it can never add a command."""
        if not BOOKING_RE.fullmatch(booking):
            raise ValueError(f"not a booking id: {booking!r}")
        argv = [arg.replace("{booking}", booking) for arg in shlex.split(self.guest_token_cmd or "")]
        return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False).stdout.strip()

    def _staff(self) -> dict[str, str]:
        if not self.staff_token:
            return {}
        if self.staff_header.lower() == "authorization":
            return {"Authorization": f"Bearer {self.staff_token}"}
        return {self.staff_header: self.staff_token}

    def rest_headers(self, booking: str | None = None) -> dict[str, str]:
        h = {"User-Agent": "arbio-swarm/1"}
        h.update(self._staff())
        gp = self.guest_params(booking)
        if gp:
            h["X-Guest-Token"] = next(iter(gp.values()))
        return h

    def rest_params(self, booking: str | None = None) -> dict[str, str]:
        return self.guest_params(booking)

    def call_ws(self, booking: str | None, *, mode: str = "text", opening: str | None = None,
                standby: bool = True) -> tuple[str, dict[str, str]]:
        q: dict[str, str] = {"mode": mode}
        if booking:
            q["booking"] = booking
        if opening and not standby:
            q["opening"] = opening
        if standby:
            q["standby"] = "1"
        # A guest-link call only gets what a guest may see (no tool results, Decision 1, notes, flags): the checks
        # need those, so by default the harness calls as staff (the phone-line simulation). --call-auth guest tests the
        # guest path itself.
        if self.call_auth == "guest" or (self.call_auth == "auto" and not self.staff_token):
            q.update(self.guest_params(booking))
        elif self.staff_token:
            q["token"] = self.staff_token
        return f"{self.ws_base}/ws/call?{urllib.parse.urlencode(q)}", {"User-Agent": "arbio-swarm/1"}

    def ops_ws(self) -> tuple[str, dict[str, str]]:
        q = {}
        if self.staff_token:
            q["token"] = self.staff_token
        url = f"{self.ws_base}/ws/ops" + (f"?{urllib.parse.urlencode(q)}" if q else "")
        return url, self.rest_headers()


# ---------------------------------------------------------------- bookings

def phase_of(b: dict[str, Any], today: str = SNAPSHOT_DATE) -> str:
    ci, co = (b.get("check_in") or "")[:10], (b.get("check_out") or "")[:10]
    if not ci:
        return "unknown"
    if co < today:
        return "past"
    if ci > today:
        return "upcoming"
    return "in_house"


def lang_of(b: dict[str, Any]) -> str:
    m = re.search(r"lang (\w+)", b.get("guest_tier") or "")
    return m.group(1) if m else "en"


def load_local_bookings() -> list[dict[str, Any]]:
    """Fallback when /api/bookings is not reachable: build a minimal list from data/reservations.json."""
    p = REPO_DIR / "data" / "reservations.json"
    units = {u["resourceId"]: u for u in json.loads((REPO_DIR / "data" / "units.json").read_text())}
    out = []
    for r in json.loads(p.read_text()):
        g = r.get("guest") or {}
        u = units.get(r.get("unitResourceId"), {})
        c = g.get("composition") or {}
        out.append({"booking_code": r["resourceId"], "guest_name": g.get("fullName", ""),
                    "guest_phone": g.get("phone") or "", "guest_email": g.get("email") or "",
                    "guest_tier": f"{r.get('channelName')} · {c.get('adults', 0)}A {c.get('children', 0)}C {c.get('infants', 0)}I · lang {g.get('preferredLanguage', 'en')}",
                    "flat_name": (u.get("profile") or {}).get("name", r.get("listingName", "")),
                    "check_in": f"{r['arrivalDate']} {r.get('checkInTime') or ''}".strip(),
                    "check_out": f"{r['departureDate']} {r.get('checkOutTime') or ''}".strip(),
                    "city": "", "smart_lock_pin": "", "wifi_ssid": "", "wifi_password": ""})
    return out


def situations() -> list[dict[str, Any]]:
    p = REPO_DIR / "data" / "situations.json"
    return json.loads(p.read_text()) if p.exists() else []


# ---------------------------------------------------------------- language detection (heuristic, no deps)

_STOP = {
    "en": "the and you is are to of it that this for with have was not can my please what when we our your will i i'm don't thanks thank hi hello there just would could".split(),
    "de": "und der die das ist nicht ich wir sie es ein eine mit für auf bitte danke hallo können kann ihr unser unsere haben habe noch auch wie was wann heute uhr gerne schon".split(),
    "pl": "i nie jest się to na że w z do co jak mi mnie jestem czy proszę dziękuję dzień dobry mamy nas już tak ale bo może możemy pan pani".split(),
    "fr": "le la les et est pas je nous vous il elle une un des du pour avec sur bonjour merci oui ce que qui c'est dans mais on peut très".split(),
    "es": "el la los las y es no yo nosotros usted una un por para con hola gracias que qué está estamos pero muy podemos puedo como sí hay".split(),
    "it": "il lo la gli le e è non io noi lei una un per con ciao grazie che sono siamo ma molto possiamo posso come sì c'è della buongiorno".split(),
    "nl": "de het een en is niet ik wij jij u met voor op dank hallo kunnen kan ons onze hebben ook wat wanneer vandaag".split(),
}
_CHARS = {"pl": "ąćęłńśźż", "de": "äöüß", "fr": "àâçéèêëîïôûùœ", "es": "ñ¿¡áíóú", "it": "àèéìòù"}


def detect_lang(text: str) -> tuple[str, float]:
    """(language code, confidence 0..1). 'und' when too short or no signal."""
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


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text or "") if s.strip()]


def mixed_languages(text: str) -> list[tuple[str, str]]:
    """Sentences whose (confident) language differs from the reply's main language: [(lang, sentence)]."""
    main, conf = detect_lang(text)
    if main == "und":
        return []
    out = []
    for s in sentences(text):
        if len(s.split()) < 4:
            continue
        lg, c = detect_lang(s)
        if lg not in ("und", main) and c >= 0.6:
            out.append((lg, s))
    return out


# ---------------------------------------------------------------- misc

def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime()) + f".{int(time.time() * 1000) % 1000:03d}"


def percentiles(xs: list[float], ps: tuple[int, ...] = (50, 90, 95, 99)) -> dict[str, float | None]:
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return {f"p{p}": None for p in ps} | {"n": 0, "max": None}
    out: dict[str, float | None] = {}
    for p in ps:
        k = min(len(xs) - 1, max(0, int(round(p / 100 * (len(xs) - 1)))))
        out[f"p{p}"] = round(xs[k], 2)
    out["n"] = len(xs)
    out["max"] = round(xs[-1], 2)
    return out


async def backoff_sleep(attempt: int, base: float = 1.5, cap: float = 30.0) -> None:
    await asyncio.sleep(min(cap, base * (2 ** attempt)) * (0.6 + 0.8 * random.random()))


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


class WeightedSemaphore:
    """A group of n guests takes n slots at once, so contention groups start together."""

    def __init__(self, capacity: int):
        self.capacity = capacity
        self.used = 0
        self.cond = asyncio.Condition()

    async def acquire(self, n: int) -> None:
        n = min(n, self.capacity)
        async with self.cond:
            await self.cond.wait_for(lambda: self.used + n <= self.capacity)
            self.used += n

    async def release(self, n: int) -> None:
        n = min(n, self.capacity)
        async with self.cond:
            self.used -= n
            self.cond.notify_all()
