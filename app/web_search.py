"""Internet search for the voice agent (Tavily): provider outages, local services, opening hours.

Only the agent's query goes out. The system prompt forbids guest names, booking ids or phone numbers in it.
"""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

TAVILY_URL = "https://api.tavily.com/search"
PII_RE = re.compile(r"rsv-[0-9a-f]{12}|\+?\d[\d \-]{7,}\d|[\w.+-]+@[\w-]+\.[\w.]+")


async def web_search(query: str, *, max_results: int = 5) -> dict[str, Any]:
    key = os.getenv("TAVILY_API_KEY", "").strip()
    if not key:
        return {"ok": False, "error": "Web search is not configured (TAVILY_API_KEY missing)."}
    query = PII_RE.sub("", query).strip()[:300]
    if not query:
        return {"ok": False, "error": "Empty query."}
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            r = await client.post(
                TAVILY_URL,
                headers={"Authorization": f"Bearer {key}"},
                json={"query": query, "search_depth": "basic", "max_results": max_results, "include_answer": True},
            )
            r.raise_for_status()
            data = r.json()
    except Exception as exc:
        return {"ok": False, "error": f"Web search failed: {exc}"}
    return {
        "ok": True,
        "query": query,
        "answer": data.get("answer"),
        "results": [
            {"title": x.get("title"), "url": x.get("url"), "snippet": (x.get("content") or "")[:400]}
            for x in data.get("results", [])[:max_results]
        ],
        "caution": "Web results can be old or about another area. Say 'it looks like' and never promise a fix time you only read online.",
    }
