"""Adapter over the Arbio BBH 2026 data pack (data/*.json).

Turns the pack's reservations, units, locks and knowledge into the flat
`bookings` rows the ticket system uses, and serves the extra flat context
(equipment, open jobs, knowledge notes) the voice agent looks up mid-call.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.config import BASE_DIR  # also loads .env

# Arbio's data pack is not part of the repository (see README, "Data pack"). ARBIO_DATA_DIR points elsewhere,
# e.g. at the synthetic pack in tests/fixtures/pack.
DATA_DIR = Path(os.getenv("ARBIO_DATA_DIR") or BASE_DIR / "data").resolve()
SNAPSHOT_DATE = "2026-11-28"
CLEANING_PARTNER = {"Berlin": "CleanCrew Berlin", "Wien": "Sauber & Co Wien"}


class DataPackMissing(FileNotFoundError):
    """A tool needed Arbio's data pack, which is not installed (the app then runs on its built-in sample bookings)."""


def available() -> bool:
    """True when the data pack is installed; without it the app runs on the small built-in sample bookings."""
    return (DATA_DIR / "reservations.json").exists()


# Vendor companies are internal: a guest hears "our technician at 14:00", never the contractor's name.
VENDOR_ROLE = {"Technician": "our technician", "Team": "our cleaning team"}


@lru_cache(maxsize=1)
def vendor_aliases() -> list[tuple[re.Pattern[str], str]]:
    """(pattern, guest wording) for every contractor and cleaning-partner company in the pack, longest name first."""
    if not available():
        return []
    names: dict[str, str] = {}
    for p in _pack()["people"]:
        role = VENDOR_ROLE.get(p.get("type"))
        if role == "our cleaning team" and p["name"] not in CLEANING_PARTNER.values():
            continue   # Arbio's own teams keep their names
        if role:
            for n in (p["name"], (p.get("attributes") or {}).get("company")):
                if n:
                    names[n] = role
    return [(re.compile(re.escape(n), re.I), role) for n, role in sorted(names.items(), key=lambda x: -len(x[0]))]


def without_vendor_names(obj: Any) -> Any:
    """obj (text, dict, list) with contractor company names replaced by the guest wording."""
    if isinstance(obj, str):
        for rx, role in vendor_aliases():
            # "Our technician comes" at the start of a sentence, "our technician" inside one.
            obj = rx.sub(lambda m, r=role: r.capitalize() if not m.string[:m.start()].strip()
                         or m.string[:m.start()].rstrip()[-1] in ".!?:" else r, obj)
        return obj
    if isinstance(obj, dict):
        return {k: without_vendor_names(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [without_vendor_names(v) for v in obj]
    return obj


@lru_cache(maxsize=1)
def _pack() -> dict[str, Any]:
    if not available():
        raise DataPackMissing(f"Arbio's data pack is not installed in {DATA_DIR} (see README, 'Data pack')")
    load = lambda name: json.loads((DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))
    pack = {
        name: load(name)
        for name in ["properties", "units", "reservations", "knowledge", "smart_locks", "cleaning_and_repairs", "people"]
    }
    pack["by_pms"] = {p["pmsId"]: p for p in pack["properties"] + pack["units"]}
    pack["units_by_id"] = {u["resourceId"]: u for u in pack["units"]}
    pack["locks_by_id"] = {d["resourceId"]: d for d in pack["smart_locks"]["devices"]}
    # Every door/key-box code in the pack is withheld from model contexts, tool results and analytics.
    from app.security import register_codes
    register_codes([c["code"] for c in pack["smart_locks"]["accessCodes"]]
                   + [(s.get("lock") or {}).get("defaultCode") for n in pack["properties"] + pack["units"]
                      for s in (n.get("accessInfo") or {}).get("checkInSteps", [])])
    return pack


def _ancestors(unit: dict[str, Any]) -> list[dict[str, Any]]:
    """unit, building, property, city — nearest first."""
    pack = _pack()
    chain, node = [unit], unit
    while node.get("parent"):
        node = pack["by_pms"][node["parent"]]
        chain.append(node)
    return chain


def _apartment_lock(unit: dict[str, Any], reservation_id: str) -> dict[str, str]:
    pack = _pack()
    for step in unit.get("accessInfo", {}).get("checkInSteps", []):
        lock = step.get("lock") or {}
        lock_id = lock.get("smartLockResourceId")
        if lock_id and lock_id in pack["locks_by_id"]:
            dev = pack["locks_by_id"][lock_id]
            code = next(
                (c["code"] for c in pack["smart_locks"]["accessCodes"]
                 if c["smartLockResourceId"] == lock_id and c["reservationResourceId"] == reservation_id
                 and c["status"] in ("active", "scheduled", "pending")),
                "not issued",
            )
            battery = f", battery {dev['batteryLevel']}%" if dev.get("batteryLevel") is not None else ""
            status = dev["status"] + battery
            if dev.get("batteryLevel") is not None and dev["batteryLevel"] < 15:
                status = f"low_battery_warning ({dev['status']}{battery})"
            return {"model": f"{dev['provider']} {dev['deviceKind']}", "id": lock_id, "pin": code, "status": status}
        if lock.get("type") == "physical_key":
            return {
                "model": f"physical key in {lock.get('storageType') or 'key box'} ({lock.get('storageBrand') or 'n/a'})",
                "id": "none",
                "pin": lock.get("defaultCode") or "see check-in guide",
                "status": "no smart lock (physical key)",
            }
    return {"model": "unknown", "id": "none", "pin": "n/a", "status": "no smart lock on record"}


def seed_bookings() -> list[dict[str, Any]]:
    """Reservations in house or arriving on the snapshot date, as bookings rows."""
    pack = _pack()
    rows = []
    for r in pack["reservations"]:
        # Recent past guests (they call about compensation, lost items, invoices) up to the next two weeks of arrivals.
        if not ("2026-11-07" <= r["departureDate"] and r["arrivalDate"] <= "2026-12-12"):
            continue
        if r["lifecycleState"] in ("cancelled", "expired", "no_show"):
            continue
        unit = pack["units_by_id"][r["unitResourceId"]]
        chain = _ancestors(unit)
        prop = next(n for n in chain if n["layer"] == "property")
        city = next(n for n in chain if n["layer"] == "city")["city"]
        prof = unit["profile"]
        tech = prof.get("technical") or {}
        wifi = prof.get("wifiDetails") or {}
        lock = _apartment_lock(unit, r["resourceId"])
        g, comp = r["guest"], r["guest"]["composition"]
        broken = [
            f"{a['name']} is {a['status']}" + (f" ({a['statusNote']})" if a.get("statusNote") else "")
            for a in unit.get("equipmentAndAmenities", []) if a["status"] != "operational"
        ]
        notes = " | ".join(x for x in [
            (r.get("operationalData") or {}).get("guestNotes"),
            "; ".join(broken) if broken else None,
            (unit.get("operationalInfo") or {}).get("notes"),
        ] if x)
        rows.append({
            "booking_code": r["resourceId"],
            "guest_name": g["fullName"],
            "guest_phone": g.get("phone") or "",
            "guest_email": g.get("email") or "",
            "guest_tier": f"{r['channelName']} · {comp['adults']}A {comp['children']}C {comp['infants']}I · lang {g.get('preferredLanguage') or '?'}",
            "flat_name": prof["name"],
            "flat_address": (prop["profile"].get("address") or {}).get("fullAddress", ""),
            "city": city,
            "floor": prof.get("locationInBuilding") or f"floor {prof.get('floor')}",
            "check_in": f"{r['arrivalDate']} {r.get('checkInTime') or ''}".strip(),
            "check_out": f"{r['departureDate']} {r.get('checkOutTime') or ''}".strip(),
            "total_eur": int(round(r["totalPrice"] or 0)),
            "smart_lock_model": lock["model"],
            "smart_lock_id": lock["id"],
            "smart_lock_pin": lock["pin"],
            "smart_lock_status": lock["status"],
            "wifi_ssid": wifi.get("ssid") or "n/a",
            "wifi_password": wifi.get("password") or "n/a",
            "heating_system": " / ".join(x for x in [tech.get("heating"), tech.get("boiler")] if x) or "n/a",
            "cleaning_partner": CLEANING_PARTNER.get(city, "local cleaning partner"),
            "notes": notes[:900],
        })
    rows.append(UNVERIFIED_CALLER)
    return rows


UNVERIFIED_CALLER: dict[str, Any] = {
    "booking_code": "UNVERIFIED-CALLER",
    "guest_name": "Unverified caller",
    "guest_phone": "", "guest_email": "", "guest_tier": "not identified yet",
    "flat_name": "unknown flat", "flat_address": "", "city": "", "floor": "",
    "check_in": "", "check_out": "", "total_eur": 0,
    "smart_lock_model": "unknown", "smart_lock_id": "none", "smart_lock_pin": "n/a",
    "smart_lock_status": "unknown", "wifi_ssid": "n/a", "wifi_password": "n/a",
    "heating_system": "n/a", "cleaning_partner": "n/a",
    "notes": "Placeholder for callers whose booking could not be matched yet.",
}


# ---------------------------------------------------------------------------
# Other guests' details are removed from everything Mia reads, so she cannot repeat what she never saw.
# ---------------------------------------------------------------------------

_RSV_RE = re.compile(r"rsv-[0-9a-f]{12}")


def _any_of(parts: set[str]) -> str:
    return "|".join(sorted(parts, key=len, reverse=True)) or r"(?!)"


def _name_pattern(words: list[str]) -> str:
    return r"\s+".join(re.escape(w) for w in words)


def _phone_pattern(phone: str) -> str:
    return r"[\s\-/().]*".join(re.sub(r"\D", "", phone)[-8:])   # the end, so +49 176..., 0049 176... and 0176... all match


@lru_cache(maxsize=1)
def _guest_patterns() -> dict[str, re.Pattern[str]]:
    pack = _pack()
    team = {w for p in pack["people"] for w in re.findall(r"\w+", p["name"].lower())}
    names, surnames, emails, phones = set(), set(), set(), set()
    for r in pack["reservations"]:
        g = r["guest"]
        words = (g.get("fullName") or "").split()
        if len(words) >= 2:
            names.add(_name_pattern(words))
            if words[-1].lower() not in team:   # a technician with the same surname must stay readable
                surnames.add(re.escape(words[-1]))
        if g.get("email"):
            emails.add(re.escape(g["email"]))
        if len(re.sub(r"\D", "", g.get("phone") or "")) >= 8:
            phones.add(_phone_pattern(g["phone"]))
    return {
        "name": re.compile(rf"\b(?:{_any_of(names)})\b", re.I),
        "surname": re.compile(rf"\b((?:Herrn?|Frau|Familie|Family|Mr\.?|Mrs\.?|Ms\.?|Gast|[Gg]uest)\s+)({_any_of(surnames)})\b"),
        "email": re.compile(rf"(?:{_any_of(emails)})", re.I),
        "phone": re.compile(rf"\+?(?:\d[\s\-/().]*){{0,7}}(?:{_any_of(phones)})(?!\d)"),
    }


def redact_other_guests(value: Any, booking_code: str) -> Any:
    """Replaces other guests' names, contacts and reservation ids in text, also inside lists and dicts."""
    r = _reservation(booking_code)
    g = r["guest"] if r else {}
    own_name = " ".join((g.get("fullName") or "").lower().split())
    own_surname = own_name.split()[-1] if own_name else ""
    own_email = (g.get("email") or "").lower()
    own_phone = re.sub(r"\D", "", g.get("phone") or "")
    p = _guest_patterns()

    def clean(text: str) -> str:
        text = _RSV_RE.sub(lambda m: m[0] if m[0] == booking_code else "[another booking]", text)
        text = p["email"].sub(lambda m: m[0] if m[0].lower() == own_email else "[contact removed]", text)
        text = p["phone"].sub(lambda m: m[0] if len(own_phone) >= 8 and re.sub(r"\D", "", m[0])[-8:] == own_phone[-8:] else "[contact removed]", text)
        text = p["name"].sub(lambda m: m[0] if " ".join(m[0].lower().split()) == own_name else "another guest", text)
        return p["surname"].sub(lambda m: m[0] if m[2].lower() == own_surname else "another guest", text)

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return clean(v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    return walk(value)


ISSUE_TOPICS: dict[str, tuple[str, ...]] = {   # word beginnings, in the languages guests write
    "heating": ("heat", "heiz", "radiator", "boiler", "therme", "cold", "kalt", "ogrzew", "grzejnik", "zimno", "chauff", "froid",
                "calef", "riscald", "fredd"),
    "water": ("water", "wasser", "warmwasser", "shower", "dusch", "leak", "woda", "wody", "eau", "douche", "agua", "acqua"),
    "power": ("power", "strom", "electric", "elektri", "fuse", "sicherung", "prąd", "électr", "eléctr", "elettr"),
    "internet": ("wifi", "wlan", "internet", "router"),
    "access": ("door", "tür", "haustür", "lock", "schloss", "code", "keypad", "schlüssel", "intercom", "drzwi", "porte", "puerta", "porta"),
    "lift": ("lift", "elevator", "aufzug", "winda", "ascenseur", "ascensor"),
    "noise": ("noise", "noisy", "loud", "lärm", "laut", "party", "hałas", "bruit", "ruido", "rumore"),
}


def issue_topics(text: str) -> set[str]:
    words = re.findall(r"\w+", (text or "").lower().replace("wi-fi", "wifi"))
    return {topic for topic, stems in ISSUE_TOPICS.items() if any(w.startswith(stems) for w in words)}


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-zäöüß0-9]{3,}", (text or "").lower())}


def flat_context(booking_code: str, issue: str = "") -> dict[str, Any]:
    """Extra facts for a booking's flat: equipment, technical setup, open jobs, matching knowledge notes."""
    pack = _pack()
    r = next((x for x in pack["reservations"] if x["resourceId"] == booking_code), None)
    if not r:
        return {"ok": False, "error": f"No reservation {booking_code} in the data pack."}
    unit = pack["units_by_id"][r["unitResourceId"]]
    chain = _ancestors(unit)
    chain_ids = {n["resourceId"] for n in chain}
    prof = unit["profile"]

    equipment = [
        {"name": a["name"], "status": a["status"], "location": a.get("location"),
         "note": a.get("statusNote"), "instructions": a.get("instructions")[:3] if a.get("instructions") else None}
        for a in unit.get("equipmentAndAmenities", [])
        if a["status"] != "operational" or not issue or _words(a["name"]) & _words(issue)
    ][:12]
    open_jobs = [
        {"job": j["name"], "department": j["department"], "scheduled": f"{j['scheduledDate']} {j.get('scheduledTime') or ''}".strip(),
         "assignees": j["assignees"], "notes": j.get("notes")}
        for j in pack["cleaning_and_repairs"]
        if j["unitResourceId"] == unit["resourceId"] and j["status"] == "not_started"
    ]
    q = _words(issue)
    scored = []
    for k in pack["knowledge"]:
        if k["status"] != "published":
            continue
        if not any(link["resourceId"] in chain_ids for link in k["links"]):
            continue
        rev = k["latestRevision"]
        overlap = len(q & _words(rev["title"] + " " + rev["bodyMarkdown"] + " " + " ".join(rev.get("tags") or [])))
        scored.append((overlap, rev["createdAt"], rev))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    knowledge = [
        {"title": rev["title"], "written": rev["createdAt"][:10],
         "body": redact_other_guests(rev["bodyMarkdown"], booking_code)[:700]}   # before cutting, so no half name is left
        for overlap, _, rev in scored[:3] if overlap or not issue
    ]
    faqs = [f for n in chain for f in ((n.get("operationalInfo") or {}).get("faqs") or [])]
    faqs = [f for f in faqs if not q or q & _words(f.get("title", "") + " " + f.get("description", ""))][:4]
    return redact_other_guests({
        "ok": True,
        "flat": prof["name"],
        "technical": prof.get("technical"),
        "facilities": prof.get("facilities"),
        "equipment": equipment,
        "open_jobs": open_jobs,
        "faqs": faqs,
        "knowledge_notes": knowledge,
        "caution": "Knowledge notes are written by colleagues and may be outdated. Prefer unit data when they disagree.",
    }, booking_code)


def flat_texts(booking_code: str) -> list[tuple[str, str]]:
    """Every written fact about the guest's flat and its building, property and city, as (source, text): notes,
    access and parking info, facilities, equipment with its location, and the published knowledge notes linked to
    them. The process flows (backup key, items, parking, neighbouring wifi) search these."""
    pack = _pack()
    r = _reservation(booking_code)
    if not r:
        return []
    unit = pack["units_by_id"][r["unitResourceId"]]
    chain = _ancestors(unit)
    ids = {n["resourceId"] for n in chain}
    out: list[tuple[str, str]] = []
    for n in chain:
        name = (n.get("profile") or {}).get("name") or n.get("layer", "")
        if (n.get("operationalInfo") or {}).get("notes"):
            out.append((f"{name}: notes", n["operationalInfo"]["notes"]))
        access = n.get("accessInfo") or {}
        if (access.get("parking") or {}).get("instructions"):
            out.append((f"{name}: parking", access["parking"]["instructions"]))
        for step in access.get("checkInSteps") or []:
            out.append((f"{name}: access {step.get('name', '')}", " ".join(filter(None, [step.get("additionalInfo"), *(
                m.get("instructions") or "" for m in step.get("accessMethods") or [])]))))
        for k, v in ((n.get("profile") or {}).get("facilities") or {}).items():
            if v:
                out.append((f"{name}: {k}", str(v)))
    for a in unit.get("equipmentAndAmenities", []):
        out.append((f"equipment: {a['name']}", f"{a['name']} ({a['status']}) {a.get('location') or ''}".strip()))
    for k in pack["knowledge"]:
        if k["status"] == "published" and any(link["resourceId"] in ids for link in k["links"]):
            out.append((f"knowledge: {k['latestRevision']['title']}", k["latestRevision"]["bodyMarkdown"]))
    return [(src, redact_other_guests(text, booking_code)) for src, text in out if text]


# ---------------------------------------------------------------------------
# Generic investigation tools (derived from patterns across all 14 situations):
# who is staying, is the problem bigger than this flat, who can help today,
# what does the calendar allow, which flat could the guest move to.
# ---------------------------------------------------------------------------

SNAPSHOT = datetime.fromisoformat("2026-11-28T10:00:00+01:00")
ACTIVE_STATES = {"booked", "confirmed", "pre_checkin", "during_stay"}


@lru_cache(maxsize=1)
def _extra() -> dict[str, Any]:
    load = lambda name: json.loads((DATA_DIR / f"{name}.json").read_text(encoding="utf-8"))
    return {"emails": load("emails"), "conversations": load("conversations")}


def _reservation(booking_code: str) -> dict[str, Any] | None:
    return next((r for r in _pack()["reservations"] if r["resourceId"] == booking_code), None)


def _layer(chain: list[dict[str, Any]], layer: str) -> dict[str, Any] | None:
    return next((n for n in chain if n["layer"] == layer), None)


def stay_info(booking_code: str) -> dict[str, Any]:
    r = _reservation(booking_code)
    if not r:
        return {}
    g, c = r["guest"], r["guest"]["composition"]
    dep = datetime.fromisoformat(r["departureDate"] + "T12:00:00+01:00")
    return {
        "guests": f"{c['adults']} adults, {c['children']} children, {c['infants']} infants, {c['pets']} pets",
        "arrival": f"{r['arrivalDate']} {r.get('checkInTime') or ''}".strip(),
        "departure": f"{r['departureDate']} {r.get('checkOutTime') or ''}".strip(),
        "nights_left": max(0, (dep.date() - SNAPSHOT.date()).days),
        "purpose": (g.get("trip") or {}).get("purposeOfTravel"),
        "language": g.get("preferredLanguage"),
        "channel": r["channelName"],
        "payment": r["paymentState"],
        "guest_notes": (r.get("operationalData") or {}).get("guestNotes"),
        "invoice_to": (r.get("operationalData") or {}).get("invoiceTo"),
    }


def who_can_help(city: str) -> list[dict[str, Any]]:
    """Teams and partners for this city with their real availability (weekends and nights matter)."""
    out = []
    for p in _pack()["people"]:
        a = p.get("attributes") or {}
        if p["type"] in ("Tool", "System", "Owner"):
            continue
        if p["type"] == "Employee" or p["type"] == "Cleaner":
            continue  # hand over to teams, not to individual people
        if a.get("city") and a["city"] != city:
            continue
        out.append({"name": p["name"], "kind": p["type"], "what": (p.get("description") or "")[:140] or None,
                    "availability": a.get("availability")})
    return out


def flat_context_plus(booking_code: str, issue: str = "") -> dict[str, Any]:
    ctx = flat_context(booking_code, issue)
    if not ctx.get("ok"):
        return ctx
    r = _reservation(booking_code)
    unit = _pack()["units_by_id"][r["unitResourceId"]]
    chain = _ancestors(unit)
    city = _layer(chain, "city")["city"]
    ctx["stay"] = stay_info(booking_code)
    ctx["unit_data_updated"] = unit.get("updatedAt", "")[:10]
    ctx["who_can_help_today"] = who_can_help(city)
    ctx["access_steps"] = [
        {"step": s.get("name"), "how": [m.get("instructions") for m in s.get("accessMethods") or []],
         "lock": (s.get("lock") or {}).get("type"), "info": s.get("additionalInfo")}
        for n in reversed(chain) for s in (n.get("accessInfo") or {}).get("checkInSteps", [])
    ]
    return ctx


def wider_problem(booking_code: str, issue: str = "") -> dict[str, Any]:
    """Is it only this flat, the whole building, or something outside (provider, building management)?"""
    pack, extra = _pack(), _extra()
    r = _reservation(booking_code)
    if not r:
        return {"ok": False, "error": "unknown booking"}
    unit = pack["units_by_id"][r["unitResourceId"]]
    chain = _ancestors(unit)
    building, prop = _layer(chain, "building"), _layer(chain, "property")
    addr = (prop["profile"].get("address") or {})
    same_building = [u for u in pack["units"] if u["parent"] == unit["parent"] and u["resourceId"] != unit["resourceId"]]
    same_property = [u for u in pack["units"] if u["pmsId"].startswith(prop["pmsId"] + ".") and u["resourceId"] != unit["resourceId"]]
    unit_ids = {u["resourceId"] for u in same_property}
    res_unit = {x["resourceId"]: x["unitResourceId"] for x in pack["reservations"]}
    since = SNAPSHOT - timedelta(hours=36)
    topics = issue_topics(issue)
    building_ids = {u["resourceId"] for u in same_building}

    # Only how many flats report the same thing: never what another guest wrote, or which flat it was.
    reporting: set[str] = set()
    for c in extra["conversations"]:
        u_id = res_unit.get(c["reservationResourceId"])
        if u_id not in unit_ids or c["reservationResourceId"] == booking_code:
            continue
        if any(m["isIncoming"] and since <= datetime.fromisoformat(m["date"]) <= SNAPSHOT and topics & issue_topics(m["body"])
               for m in c["messages"]):
            reporting.add(u_id)
    neighbour_reports = {
        "topics": sorted(topics) or "not recognised: describe the issue as heating, water, power, internet, access, lift or noise",
        "flats_same_building": len(reporting & building_ids),
        "flats_elsewhere_on_the_property": len(reporting - building_ids),
        "period": "last 36 hours",
    }
    street = (addr.get("street") or "").lower()
    names = {prop["profile"].get("name", "").lower(), street}
    from app.security import scrub_text
    emails = [
        {"from": scrub_text(redact_other_guests(e["from"]["name"], booking_code)), "received": e["receivedAt"][:16],
         "subject": scrub_text(redact_other_guests(e["subject"], booking_code)),
         "body": scrub_text(redact_other_guests(e["body"], booking_code))[:500]}   # redacted before cutting
        for e in extra["emails"]
        if any(n and n in (e["subject"] + " " + e["body"]).lower() for n in names)
    ]
    jobs = [
        {"where": "same building" if j["unitResourceId"] in building_ids else "same property", "job": j["name"], "department": j["department"],
         "scheduled": j["scheduledDate"], "status": j["status"], "notes": j.get("notes")}
        for j in pack["cleaning_and_repairs"]
        if j["unitResourceId"] in unit_ids and j["department"] == "maintenance"
        and (j["status"] == "not_started" or j["scheduledDate"] >= (SNAPSHOT - timedelta(days=10)).date().isoformat())
    ]
    notes = [n["operationalInfo"]["notes"] for n in (building, prop) if n and (n.get("operationalInfo") or {}).get("notes")]
    return redact_other_guests({
        "ok": True,
        "address_area": f"{addr.get('zipCode', '')} {addr.get('city', '')}".strip(),
        "building_notes": notes,
        "other_flats_same_building": len(same_building),
        "other_flats_reporting_the_same": neighbour_reports,
        "ops_mailbox_mentions": emails,
        "recent_or_open_repairs_nearby": jobs[:8],
        "hint": (
            "If other guests or emails report the same thing, it is probably the building or the provider, not this flat: "
            "then the building management or provider must fix it and Arbio staff must not touch central systems. "
            "For outages outside the building use web_search (area, provider, 'Störung'). Never reveal other guests' details."
        ),
    }, booking_code)


def calendar(booking_code: str, days: int = 14) -> dict[str, Any]:
    """Arrivals, departures and planned cleanings for the caller's flat, for late check-out, early check-in or extensions."""
    pack = _pack()
    r = _reservation(booking_code)
    if not r:
        return {"ok": False, "error": "unknown booking"}
    uid = r["unitResourceId"]
    start, end = (SNAPSHOT - timedelta(days=1)).date().isoformat(), (SNAPSHOT + timedelta(days=days)).date().isoformat()
    stays = sorted(
        ({"arrival": f"{x['arrivalDate']} {x.get('checkInTime') or ''}".strip(),
          "departure": f"{x['departureDate']} {x.get('checkOutTime') or ''}".strip(),
          "who": "the caller" if x["resourceId"] == booking_code else "another guest",
          "is_caller": x["resourceId"] == booking_code,
          **({"guests": x["guest"]["composition"]["numberOfGuests"], "state": x["lifecycleState"]}
             if x["resourceId"] == booking_code else {})}
         for x in pack["reservations"]
         if x["unitResourceId"] == uid and x["lifecycleState"] in ACTIVE_STATES
         and x["departureDate"] >= start and x["arrivalDate"] <= end),
        key=lambda s: s["arrival"],
    )
    from app.security import scrub_text
    cleanings = [
        {"job": j["name"], "date": j["scheduledDate"], "time": j.get("scheduledTime"), "status": j["status"],
         "assignees": j["assignees"], "notes": scrub_text(j.get("notes") or "", {"guest_name": r["guest"].get("fullName")}) or None}
        for j in pack["cleaning_and_repairs"]
        if j["unitResourceId"] == uid and start <= j["scheduledDate"] <= end
    ]
    return {"ok": True, "flat": pack["units_by_id"][uid]["profile"]["name"], "stays": stays,
            "jobs": redact_other_guests(cleanings, booking_code),
            "rule": "Never promise late check-out, early check-in or an extension before the next stay and the cleaning allow it; "
                    "the cleaning partner and Guest Communication confirm."}


MOVE_RANKS = ("same building, same type", "same building, equal or better", "nearby, same category", "elsewhere in the city")


def _beds(u: dict[str, Any]) -> int:
    return len((u.get("profile") or {}).get("beds") or [])


def _move_rank(u: dict[str, Any], cur: dict[str, Any]) -> int:
    """HOW_WE_WORK template 10, step 3: same building and type; same building equal or better; nearby (the same
    property) and the same category; anywhere in the city."""
    same_building = u["parent"] == cur["parent"]
    same_type = (u.get("profile") or {}).get("unitType") == (cur.get("profile") or {}).get("unitType")
    equal_or_better = (u.get("bedrooms") or 0) >= (cur.get("bedrooms") or 0) and _beds(u) >= _beds(cur)
    nearby = u["pmsId"].split(".")[1] == cur["pmsId"].split(".")[1]
    if same_building and same_type and equal_or_better:
        return 0
    if same_building and equal_or_better:
        return 1
    if nearby and same_type:
        return 2
    return 3


def downgrade(u: dict[str, Any], cur: dict[str, Any]) -> str | None:
    """What the guest gets less of in the replacement, said clearly to the guest (template 10, step 5)."""
    less = []
    if (u.get("bedrooms") or 0) < (cur.get("bedrooms") or 0):
        less.append(f"{u.get('bedrooms') or 0} bedrooms instead of {cur.get('bedrooms') or 0}")
    if (u.get("profile") or {}).get("area", 0) < (cur.get("profile") or {}).get("area", 0) - 5:
        less.append("a smaller flat")
    if (u.get("profile") or {}).get("unitType") != (cur.get("profile") or {}).get("unitType"):
        less.append(f"a {(u.get('profile') or {}).get('unitType')} instead of a {(cur.get('profile') or {}).get('unitType')}")
    return "; ".join(less) or None


def unit_free(unit_id: str, check_in: str, check_out: str, ignore: str | None = None) -> bool:
    return not any(
        x["unitResourceId"] == unit_id and x["lifecycleState"] in ACTIVE_STATES and x["resourceId"] != ignore
        and x["arrivalDate"] < check_out and x["departureDate"] > check_in
        for x in _pack()["reservations"])


def alternatives(booking_code: str, check_in: str, check_out: str, guests: int | None = None) -> dict[str, Any]:
    """Free flats for a move in Arbio's order (template 10, step 3); they must fit the guests and the beds."""
    pack = _pack()
    r = _reservation(booking_code)
    if not r:
        return {"ok": False, "error": "unknown booking"}
    unit = pack["units_by_id"][r["unitResourceId"]]
    city_pms = _layer(_ancestors(unit), "city")["pmsId"]
    need = guests or r["guest"]["composition"]["numberOfGuests"]
    options = []
    for u in pack["units"]:
        if u["resourceId"] == unit["resourceId"] or not u["pmsId"].startswith(city_pms + "."):
            continue
        if (u.get("maxOccupancy") or 0) < need or _beds(u) < min(_beds(unit), need) or not unit_free(u["resourceId"], check_in, check_out):
            continue
        rank = _move_rank(u, unit)
        broken = [a["name"] for a in u.get("equipmentAndAmenities", []) if a["status"] != "operational"]
        options.append({"flat": u["profile"]["name"], "unit_id": u["resourceId"], "where": MOVE_RANKS[rank],
                        "max_guests": u.get("maxOccupancy"), "bedrooms": u.get("bedrooms"), "beds": _beds(u),
                        "downgrade": downgrade(u, unit), "broken_equipment": broken, "rank": rank})
    options.sort(key=lambda o: (o["rank"], bool(o["downgrade"])))
    return {"ok": True, "guests": need, "period": f"{check_in} to {check_out}", "options": options[:4],
            "rule": "Hold the best option with hold_flat BEFORE you mention a move to the guest; then offer that one "
                    "option with offer_move, say any downgrade clearly, and ask if they are happy to move."}


# ---------------------------------------------------------------------------
# Stay changes: extension, late check-out, early check-in. One generic engine:
# the next/previous stay, the cleaning plan and the cleaning duration decide.
# Prices for late check-out / early check-in come from Arbio's guest page mockup (extras: 30 EUR each).
# ---------------------------------------------------------------------------

# Prices of the reservation page's extras. Whether an early check-in is free or paid is NOT settled at Arbio
# (HOW_WE_WORK 2): both are settings, and the result says so.
EXTRA_PRICES = {"late_checkout": int(os.getenv("ARBIO_LATE_CHECKOUT_EUR", "30")),
                "early_checkin": int(os.getenv("ARBIO_EARLY_CHECKIN_EUR", "30"))}
DEFAULT_CLEANING_HOURS = 2.0


def _hm(t: str) -> int:
    h, m = (t or "00:00").split(":")[:2]
    return int(h) * 60 + int(m)


def _fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def cleaning_hours(unit: dict[str, Any]) -> float:
    notes = " ".join(str((n.get("operationalInfo") or {}).get("notes") or "") for n in _ancestors(unit))
    m = re.search(r"[Cc]leaning takes (\d+(?:[.,]\d+)?)\s*h", notes)
    return float(m.group(1).replace(",", ".")) if m else DEFAULT_CLEANING_HOURS


def _stays(unit_id: str) -> list[dict[str, Any]]:
    return sorted((x for x in _pack()["reservations"] if x["unitResourceId"] == unit_id and x["lifecycleState"] in ACTIVE_STATES),
                  key=lambda x: x["arrivalDate"])


def _day_label(iso_day: str) -> str:
    """'2026-12-02' -> 'Wednesday 2 December' (the model gets weekdays wrong when it computes them itself)."""
    try:
        return datetime.fromisoformat(iso_day[:10]).strftime("%A %-d %B")
    except ValueError:
        return iso_day


def check_stay_change(booking_code: str, kind: str, value: str) -> dict[str, Any]:
    """kind: extend (value = new departure YYYY-MM-DD) | late_checkout (value = HH:MM) | early_checkin (value = HH:MM)."""
    pack = _pack()
    r = _reservation(booking_code)
    if not r:
        return {"ok": False, "error": "unknown booking"}
    unit = pack["units_by_id"][r["unitResourceId"]]
    stays = _stays(unit["resourceId"])
    clean_h = cleaning_hours(unit)
    clean_min = int(clean_h * 60)
    jobs = [j for j in pack["cleaning_and_repairs"] if j["unitResourceId"] == unit["resourceId"] and j["department"] == "housekeeping"]
    out: dict[str, Any] = {"ok": True, "kind": kind, "flat": unit["profile"]["name"], "channel": r["channelName"],
                           "cleaning_duration_h": clean_h}

    if kind == "extend":
        new_dep = value
        blocker = next((x for x in stays if x["resourceId"] != booking_code and x["arrivalDate"] < new_dep
                        and x["departureDate"] > r["departureDate"]), None)
        nights = (datetime.fromisoformat(new_dep) - datetime.fromisoformat(r["departureDate"])).days
        rate = (r.get("pricing") or {}).get("nightlyRate")
        if nights <= 0:
            return {"ok": False, "error": f"New departure must be after {r['departureDate']}."}
        out["current_departure"] = f"{_day_label(r['departureDate'])} ({r['departureDate']})"
        if blocker:
            free_until = blocker["arrivalDate"]
            out.update(possible=False, reason=f"Another guest arrives on {_day_label(free_until)} ({free_until}).",
                       possible_until=free_until if free_until > r["departureDate"] else None,
                       alternatives_for_the_rest=alternatives(booking_code, max(free_until, r["departureDate"]), new_dep)["options"])
            return out
        dep_clean = next((j for j in jobs if j.get("reservationResourceId") == booking_code and j["status"] == "not_started"), None)
        out.update(
            possible=True, extra_nights=nights, nightly_rate_eur=rate, price_eur=round(nights * (rate or 0), 2),
            new_departure=f"{new_dep} {r.get('checkOutTime') or ''}".strip(), new_departure_day=_day_label(new_dep),
            invoice_to=(r.get("operationalData") or {}).get("invoiceTo"),
            cleaning_to_move=dep_clean and f"{dep_clean['name']} on {dep_clean['scheduledDate']} -> {new_dep}",
            how=("Direct booking: Arbio extends it and sends a payment link." if r["channelName"] == "direct" else
                 f"Booked on {r['channelName']}: the guest confirms the extension request on the platform; Central Ops accepts it."),
        )
        return out

    day = r["departureDate"] if kind == "late_checkout" else r["arrivalDate"]
    if kind == "late_checkout":
        std = _hm(r.get("checkOutTime") or "10:00")
        nxt = next((x for x in stays if x["resourceId"] != booking_code and x["arrivalDate"] == day), None)
        latest = std + 120 if nxt else _hm("16:00")
        if nxt:
            latest = min(latest, _hm(nxt.get("checkInTime") or "15:00") - clean_min)
        want = _hm(value)
        out.update(standard=_fmt(std), requested=value, latest_possible=_fmt(max(latest, std)),
                   possible=want <= latest, next_guest_arrives=nxt and f"{day} {nxt.get('checkInTime')}",
                   price_eur=EXTRA_PRICES["late_checkout"])
    elif kind == "early_checkin":
        std = _hm(r.get("checkInTime") or "15:00")
        prev = next((x for x in stays if x["resourceId"] != booking_code and x["departureDate"] == day), None)
        earliest = (_hm(prev.get("checkOutTime") or "10:00") + clean_min) if prev else _hm("12:00")
        want = _hm(value)
        out.update(standard=_fmt(std), requested=value, earliest_possible=_fmt(min(earliest, std)),
                   possible=want >= earliest, previous_guest_leaves=prev and f"{day} {prev.get('checkOutTime')}",
                   price_eur=EXTRA_PRICES["early_checkin"],
                   price_note="Free or paid is not settled at Arbio: this is the current setting, say it as today's price.",
                   meanwhile="Offer luggage storage or a place to wait (web_search near the flat or the station).")
    else:
        return {"ok": False, "error": "kind must be extend, late_checkout or early_checkin"}
    clean = next((j for j in jobs if j["scheduledDate"] == day and j["status"] == "not_started"), None)
    out["cleaning_that_day"] = clean and {"job": clean["name"], "time": clean.get("scheduledTime"), "assignees": clean["assignees"]}
    out["rule"] = "Late check-out and early check-in move the cleaning; the cleaning partner must confirm the new time."
    return out


# ---------------------------------------------------------------------------
# Memory: everything Arbio already said to this guest, across all their stays.
# ---------------------------------------------------------------------------

PROMISE_RE = re.compile(
    r"\b(will|we'll|i'll|is being organised|are organising|wird|werden|kommt|melden sich|"
    r"get in touch|contact you|get back to you|call you|come tomorrow|bring you)\b", re.I)


def _same_guest(r: dict[str, Any]) -> list[dict[str, Any]]:
    """This reservation and the other stays of the same person: the same full name AND the same email or phone.
    A shared email (an agency, a family address) or a common name alone never joins two guests' histories."""
    def key(x: dict[str, Any]) -> tuple[str, str, str]:
        g = x["guest"]
        return (" ".join((g.get("fullName") or "").lower().split()), (g.get("email") or "").strip().lower(),
                re.sub(r"\D", "", g.get("phone") or "")[-9:])

    name, email, phone = key(r)
    return [x for x in _pack()["reservations"]
            if x["resourceId"] == r["resourceId"]
            or (name and key(x)[0] == name and ((email and key(x)[1] == email) or (phone and key(x)[2] == phone)))]


def guest_history(booking_code: str, limit: int = 40) -> dict[str, Any]:
    """All messages between Arbio and this guest (every stay), newest last, plus open promises made by colleagues."""
    pack, extra = _pack(), _extra()
    r = _reservation(booking_code)
    if not r:
        return {"ok": False, "error": "unknown booking"}
    stays = {x["resourceId"]: x for x in _same_guest(r)}
    msgs = []
    for c in extra["conversations"]:
        if c["reservationResourceId"] not in stays:
            continue
        s = stays[c["reservationResourceId"]]
        flat = pack["units_by_id"][s["unitResourceId"]]["profile"]["name"]
        for m in c["messages"]:
            who = "guest" if m["isIncoming"] else (m.get("sentBy") or "Arbio")
            msgs.append({"at": m["date"][:16].replace("T", " "), "stay": f"{flat} {s['arrivalDate']}..{s['departureDate']}",
                         "from": who, "text": m["body"][:400]})
    msgs.sort(key=lambda m: m["at"])
    # Promises by colleagues (not automations); open if the guest wrote again afterwards without a colleague answering.
    promises = []
    for i, m in enumerate(msgs):
        if m["from"] in ("guest", "Auto-reply", "Arbio (automatic message)", "Arbio") or not PROMISE_RE.search(m["text"]):
            continue
        later_colleague = any(x["from"] not in ("guest", "Auto-reply", "Arbio (automatic message)", "Arbio") for x in msgs[i + 1:])
        promises.append({"at": m["at"], "by": m["from"], "said": m["text"][:300],
                         "followed_up_by_a_colleague_since": later_colleague})
    unanswered = msgs and msgs[-1]["from"] in ("guest", "Auto-reply")
    return redact_other_guests({
        "ok": True,
        "stays": [{"flat": pack["units_by_id"][s["unitResourceId"]]["profile"]["name"], "from": s["arrivalDate"],
                   "to": s["departureDate"], "state": s["lifecycleState"], "is_this_booking": s["resourceId"] == booking_code}
                  for s in sorted(stays.values(), key=lambda s: s["arrivalDate"])],
        "messages": msgs[-limit:],
        "colleague_promises": promises,
        "waiting_for_a_real_answer": bool(unanswered),
    }, booking_code)


def history_brief(booking_code: str) -> str:
    """Short text for the agent's context at the start of a conversation."""
    h = guest_history(booking_code, limit=10)
    if not h.get("ok") or not h["messages"]:
        return ""
    lines = [f"- {m['at']} {m['from']}: {m['text'][:180]}" for m in h["messages"][-8:]
             if m["from"] != "Arbio (automatic message)"]
    open_p = [p for p in h["colleague_promises"] if not p["followed_up_by_a_colleague_since"]]
    out = "Recent messages with this guest (all channels, all stays):\n" + "\n".join(lines)
    if open_p:
        out += "\nPROMISES COLLEAGUES MADE THAT NOBODY FOLLOWED UP: " + " | ".join(f"{p['at']} {p['by']}: {p['said'][:160]}" for p in open_p)
    if h["waiting_for_a_real_answer"]:
        out += "\nThe guest's last message only got an automatic reply: they are waiting for a real answer."
    if len(h["stays"]) > 1:
        out += "\nStays: " + "; ".join(f"{s['flat']} {s['from']}..{s['to']} ({s['state']})" for s in h["stays"])
    return out


# ---------------------------------------------------------------------------
# Bookable services, priced like the extras on Arbio's guest reservation page
# (Express Cleaning 45 EUR, Towel Change 15 EUR per set). Slots come from the
# cleaning partner's real working hours (people.json) and today's cleaning plan.
# ---------------------------------------------------------------------------

SERVICES = {
    "express_cleaning": {"title": "Express cleaning", "price_eur": 45, "per": "visit", "minutes": 120},
    "towel_change": {"title": "Towel change", "price_eur": 15, "per": "set", "minutes": 20},
}


MAX_SETS = 10


def _partner_hours(city: str) -> tuple[str, int, int]:
    """(partner name, opening hour, closing hour) from people.json, e.g. 'Every day 09:00 to 17:00'."""
    name = CLEANING_PARTNER.get(city, "cleaning partner")
    p = next((x for x in _pack()["people"] if x["name"] == name), None)
    m = re.search(r"(\d{1,2}):\d{2}\s*to\s*(\d{1,2}):\d{2}", ((p or {}).get("attributes") or {}).get("availability") or "")
    return name, (int(m.group(1)) if m else 9), (int(m.group(2)) if m else 17)


def check_service(booking_code: str, kind: str, quantity: int | None = None, preferred_time: str | None = None,
                  now: datetime | None = None) -> dict[str, Any]:
    r = _reservation(booking_code)
    if not r or kind not in SERVICES:
        return {"ok": False, "error": f"Unknown booking or service. Services: {', '.join(SERVICES)}"}
    svc = SERVICES[kind]
    unit = _pack()["units_by_id"][r["unitResourceId"]]
    city = _layer(_ancestors(unit), "city")["city"]
    partner, open_h, close_h = _partner_hours(city)
    now = now or SNAPSHOT
    try:
        qty = int(quantity or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0:
        qty = r["guest"]["composition"]["numberOfGuests"] if svc["per"] == "set" else 1
    qty = max(1, min(qty, MAX_SETS))   # never negative or absurd: the price is computed from it
    # Earliest slot: next full hour (at least 1 h ahead) inside the partner's hours, before check-out.
    start = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    if preferred_time:
        m = re.search(r"(\d{1,2})[:.](\d{2})", preferred_time)
        if m:
            start = max(start, now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0))
    if start.hour < open_h:
        start = start.replace(hour=open_h, minute=0)
    if start.hour + svc["minutes"] / 60 > close_h:
        start = (start + timedelta(days=1)).replace(hour=open_h, minute=0)
    departure = datetime.fromisoformat(r["departureDate"] + "T" + (r.get("checkOutTime") or "10:00") + ":00+01:00")
    if start >= departure:
        return {"ok": True, "possible": False, "reason": "The stay ends before the next free cleaning slot.",
                "partner": partner}
    busy = [f"{j['name']} {j['scheduledDate']} {j.get('scheduledTime') or ''}".strip()
            for j in _pack()["cleaning_and_repairs"]
            if j["unitResourceId"] == unit["resourceId"] and j["status"] == "not_started"
            and j["scheduledDate"] == start.date().isoformat()]
    total = svc["price_eur"] * (qty if svc["per"] == "set" else 1)
    say = f"{total} EUR in total" + (f" ({qty} sets x {svc['price_eur']} EUR)" if svc["per"] == "set" and qty > 1 else "")
    return {"ok": True, "possible": True, "service": svc["title"], "quantity": qty, "say_price": say,
            "price_eur": svc["price_eur"] * (qty if svc["per"] == "set" else 1), "price_rule": f"{svc['price_eur']} EUR per {svc['per']}",
            "slot": start.strftime("%a %d.%m. %H:%M"), "partner": partner, "partner_hours": f"{open_h:02d}:00-{close_h:02d}:00",
            "already_planned_that_day": busy,
            "rule": "Paid extra when the guest wants it mid-stay. Free if it fixes Arbio's fault (dirty on arrival, "
                    "missing towels or linen): then use dispatch_housekeeping instead."}


def stay_phase(booking_code: str, today: str | None = None) -> str:
    """past | in_house | upcoming, relative to the snapshot (or the replay's simulated) date."""
    r = _reservation(booking_code)
    if not r:
        return "unknown"
    d = today or SNAPSHOT.date().isoformat()
    if r["departureDate"] < d:
        return "past"
    if r["arrivalDate"] > d:
        return "upcoming"
    return "in_house"
