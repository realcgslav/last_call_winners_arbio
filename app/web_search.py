"""Internet search for the voice agent (Tavily MCP): provider outages, local services, opening hours.

Only the agent's query goes out. The system prompt forbids guest names, booking ids or phone numbers in it.
If the MCP server cannot be reached, the same search goes to Tavily's REST API so a live call is not left without it.
"""

from __future__ import annotations

import os
import re
from typing import Any

import httpx

from app import mcp_client

TAVILY_URL = "https://api.tavily.com/search"
PII_RE = re.compile(r"rsv-[0-9a-f]{12}|\+?\d[\d \-]{7,}\d|[\w.+-]+@[\w-]+\.[\w.]+")
FIELD_RE = re.compile(r"^(Title|URL|Content|ID|Raw Content|Favicon): ?(.*)$")


def parse_search_text(text: str) -> dict[str, Any]:
    """The MCP server's plain-text result ("Title: ... URL: ... Content: ...") as answer + results."""
    head, _, body = text.partition("Detailed Results:")
    answer = re.search(r"^Answer: ?(.*)", head, re.M | re.S)
    results: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    field = ""
    for line in body.split("\nImages:")[0].splitlines():
        m = FIELD_RE.match(line)
        if m:
            key = m.group(1).lower()
            if key == "title" or key in cur:   # a new result starts
                if cur:
                    results.append(cur)
                cur = {}
            cur[key] = m.group(2)
            field = key
        elif field and cur:
            cur[field] += "\n" + line          # content can span several lines
    if cur:
        results.append(cur)
    return {"answer": answer.group(1).strip() if answer else None, "results": [r for r in results if r.get("url")]}


async def _search_rest(key: str, query: str, max_results: int) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=12) as client:
        r = await client.post(
            TAVILY_URL,
            headers={"Authorization": f"Bearer {key}"},
            json={"query": query, "search_depth": "basic", "max_results": max_results, "include_answer": True},
        )
        r.raise_for_status()
        return r.json()


async def web_search(query: str, *, max_results: int = 5) -> dict[str, Any]:
    key = os.getenv("TAVILY_API_KEY", "").strip()
    if not key:
        return {"ok": False, "error": "Web search is not configured (TAVILY_API_KEY missing)."}
    query = PII_RE.sub("", query).strip()[:300]
    if not query:
        return {"ok": False, "error": "Empty query."}
    via = "mcp"
    try:
        try:
            data = await mcp_client.tavily_search(query, max_results)
        except mcp_client.McpUnavailable as exc:
            print(f"[mcp] tavily not available, using REST: {exc}", flush=True)
            via = "rest"
            data = await _search_rest(key, query, max_results)
    except Exception as exc:
        return {"ok": False, "error": f"Web search failed: {exc}"}
    if not isinstance(data, dict):
        data = parse_search_text(str(data))
    return {
        "ok": True,
        "via": via,
        "query": query,
        "answer": data.get("answer"),
        "results": [
            {"title": x.get("title"), "url": x.get("url"), "snippet": (x.get("content") or "").strip()[:400]}
            for x in data.get("results", [])[:max_results]
        ],
        "caution": "Web results can be old or about another area. Say 'it looks like' and never promise a fix time you only read online.",
    }
