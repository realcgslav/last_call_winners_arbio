"""Vectorless, reasoning-based memory (the PageIndex idea, on our own stack).

Everything Arbio knows that matters for one guest is organised as a tree:

    guest
    ├── stays                       (all bookings of this guest)
    ├── conversations by day        (pack chats + messages since 10:00, all channels)
    ├── calls/chats with Mia        (her own earlier conversations)
    ├── cases                       (timeline, tasks, promises)
    ├── flat → building → property → city   (notes, FAQs, equipment, team knowledge, ops emails)
    └── how Arbio works             (HOW_WE_WORK.md, section by section)

Retrieval is two-stage tree search with Gemini Decision 1 as the navigator: one call scores every branch for
"does this help with the request?", a second call scores the entries inside the chosen branches. No embeddings,
no vector store; every recalled entry carries its path in the tree as the source.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app import arbio_data
from app.decision_engine import ArbioDecisionEngine
from app.ticket_service import TicketSystem

HOW_WE_WORK = (Path(__file__).resolve().parent.parent / "HOW_WE_WORK.md").read_text(encoding="utf-8")


def _process_sections() -> list[tuple[str, str]]:
    parts = re.split(r"\n(?=## )", HOW_WE_WORK)
    return [(p.splitlines()[0].lstrip("# ").strip(), p.strip()) for p in parts if p.startswith("## ")]


def build_tree(booking_code: str, tickets: TicketSystem) -> list[dict[str, Any]]:
    """Branches: {title, summary, items: [{source, text}]}."""
    branches: list[dict[str, Any]] = []
    if booking_code.startswith("rsv-") and arbio_data.available():
        h = arbio_data.guest_history(booking_code, limit=500)
        if h.get("ok"):
            branches.append({"title": "Stays of this guest", "items": [
                {"source": f"Stays > {s['flat']} {s['from']}", "text": f"{s['flat']} {s['from']} to {s['to']} ({s['state']})"
                 + (" - this booking" if s["is_this_booking"] else "")} for s in h["stays"]]})
            by_day: dict[str, list[dict[str, Any]]] = {}
            for m in h["messages"]:
                by_day.setdefault(m["at"][:10], []).append(m)
            for day, ms in by_day.items():
                branches.append({"title": f"Messages on {day} ({ms[0]['stay']})", "items": [
                    {"source": f"Messages > {day} > {m['at'][11:]} {m['from']}", "text": f"{m['from']}: {m['text']}"} for m in ms]})
            if h["colleague_promises"]:
                branches.append({"title": "Promises colleagues made to this guest", "items": [
                    {"source": f"Promises > {p['at']} {p['by']}",
                     "text": f"{p['by']} promised: {p['said']} (followed up since: {p['followed_up_by_a_colleague_since']})"}
                    for p in h["colleague_promises"]]})
        ctx = arbio_data.flat_context_plus(booking_code)
        if ctx.get("ok"):
            branches.append({"title": f"The flat {ctx['flat']}: equipment, technical setup, access", "items":
                [{"source": f"Flat > equipment > {e['name']}", "text": f"{e['name']}: {e['status']}. {e.get('note') or ''} "
                  f"{' '.join(x if isinstance(x, str) else str(x) for x in (e.get('instructions') or []))}"} for e in ctx["equipment"]]
                + [{"source": "Flat > technical", "text": str(ctx.get("technical"))},
                   {"source": "Flat > facilities", "text": str(ctx.get("facilities"))}]
                + [{"source": f"Flat > access > {a['step']}", "text": f"{a['step']}: {' '.join(x if isinstance(x, str) else str(x) for x in a['how'] if x)} {a.get('info') or ''}"}
                   for a in ctx["access_steps"]]})
            branches.append({"title": "Team knowledge notes and FAQs for this flat, building and city", "items":
                [{"source": f"Knowledge > {k['title']} ({k['written']})", "text": k["body"]} for k in arbio_data.flat_context(booking_code)["knowledge_notes"]]
                + [{"source": f"FAQ > {f.get('title')}", "text": f.get("description", "")} for f in ctx["faqs"]]})
            w = arbio_data.wider_problem(booking_code)
            branches.append({"title": "Building and neighbourhood: building notes, ops emails, repairs nearby", "items":
                [{"source": "Building > notes", "text": n} for n in w["building_notes"]]
                + [{"source": "Building > other guests (counts only)", "text":
                    f"Flats reporting the same in the {w['other_flats_reporting_the_same']['period']}: "
                    f"{w['other_flats_reporting_the_same']['flats_same_building']} in the same building, "
                    f"{w['other_flats_reporting_the_same']['flats_elsewhere_on_the_property']} elsewhere on the property"}]
                + [{"source": f"Ops mailbox > {e['received']} {e['from']}", "text": f"{e['subject']}: {e['body']}"} for e in w["ops_mailbox_mentions"]]
                + [{"source": f"Repairs > {j['where']} {j['scheduled']}", "text": f"{j['job']} ({j['status']}): {j.get('notes') or ''}"}
                   for j in w["recent_or_open_repairs_nearby"]]})
            branches.append({"title": "Who can help today (teams, technicians, cleaning partners, availability)", "items":
                [{"source": f"People > {p['name']}", "text": f"{p['name']} ({p['kind']}): {p.get('what') or ''} {p.get('availability') or ''}"}
                 for p in ctx["who_can_help_today"]]})
    msgs = tickets.messages(booking_code, 100)
    if msgs:
        branches.append({"title": "Messages since 10:00 today (all channels)", "items": [
            {"source": f"Today > {m['sim_at'][11:16]} {m['sender']}", "text": f"{m['sender']}: {m['text']}"} for m in msgs]})
    calls = tickets.recent_conversations(booking_code, 20)
    if calls:
        branches.append({"title": "Earlier calls and chats with Mia", "items": [
            {"source": f"Mia > {c['started_at'][:16]} ({c['mode']})", "text": c["summary"]} for c in calls]})
    for t in [x for x in tickets.list_tickets() if x["booking_code"] == booking_code][:20]:
        branches.append({"title": f"Case {t['id']} [{t['status']}]: {t['title']}", "items": [
            {"source": f"Case {t['id']} > {e['created_at'][11:16]} {e['actor']}", "text": e["message"]}
            for e in sorted(t.get("events", []), key=lambda e: e["id"])] + (
            [{"source": f"Case {t['id']} > handoff", "text": t["handoff_summary"]}] if t.get("handoff_summary") else [])})
    for title, body in _process_sections():
        paras = [p.strip() for p in re.split(r"\n(?=\d+\. |\*\*|- )", body) if p.strip()]
        branches.append({"title": f"How Arbio works: {title}", "items": [
            {"source": f"How we work > {title}", "text": p} for p in paras]})
    from app.security import scrub_text
    own = tickets.lookup_booking(booking_code) or {}
    for b in branches:
        # The tree goes to Decision 1 and back to Mia: codes withheld, other guests' names/contacts removed.
        b["title"] = scrub_text(b["title"], own)
        b["items"] = [{"source": scrub_text(i["source"], own), "text": scrub_text(i["text"], own)}
                      for i in b["items"] if i["text"].strip()]
        b["summary"] = b["title"] + " | " + " / ".join(i["text"][:90] for i in b["items"][:6])
    return [b for b in branches if b["items"]]


async def recall(booking_code: str, query: str, tickets: TicketSystem, engine: ArbioDecisionEngine,
                 max_branches: int = 5, max_items: int = 8) -> dict[str, Any]:
    query = (query or "")[:500]
    tree = build_tree(booking_code, tickets)
    if not tree:
        return {"ok": True, "items": [], "note": "Nothing stored for this guest yet."}
    # Stage 1: which branches of the tree are worth opening?
    b_scores = await engine.relevance(query, {f"b{i}": b["summary"] for i, b in enumerate(tree)})
    ranked = sorted(((p, i) for k, p in b_scores.items() for i in [int(k[1:])]), reverse=True)
    chosen = [i for p, i in ranked if p >= 0.4][:max_branches] or [i for _, i in ranked[:2]]
    # Stage 2: which entries inside them?
    items = {f"i{bi}_{j}": it for bi in chosen for j, it in enumerate(tree[bi]["items"])}
    i_scores = await engine.relevance(query, {k: f"[{v['source']}] {v['text']}" for k, v in items.items()})
    best = sorted(((p, k) for k, p in i_scores.items()), reverse=True)
    picked = [(p, items[k]) for p, k in best if p >= 0.4][:max_items] or [(p, items[k]) for p, k in best[:3]]
    return {
        "ok": True,
        "query": query,
        "items": [{"source": it["source"], "text": it["text"][:700], "relevance": round(p, 2)} for p, it in picked],
        "opened_branches": [tree[i]["title"] for i in chosen],
        "tree_size": {"branches": len(tree), "entries": sum(len(b["items"]) for b in tree)},
        "note": "Each entry has its source path. Data can disagree: newest and flat-specific information wins.",
    }
