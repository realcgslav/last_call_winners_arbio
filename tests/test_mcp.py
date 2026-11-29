"""Offline tests for the MCP integration (no server, no network)."""

import asyncio
from types import SimpleNamespace

import pytest

from app import mcp_client
from app import web_search as ws
from app.analytics import ClickHouseSettings, ClickHouseStore
from app.security import RateLimiter


def result(text, error=False):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)], isError=error, structuredContent=None)


def test_result_payload():
    assert mcp_client.result_payload(result('{"a": 1}')) == {"a": 1}
    assert mcp_client.result_payload(result("plain")) == "plain"
    with pytest.raises(mcp_client.McpToolError, match="bad sql"):
        mcp_client.result_payload(result("bad sql", error=True))


def test_parse_search_text():
    text = ("Request ID: r1\nAnswer: It is open.\nDetailed Results:\n\nTitle: Café A\nID: x\nURL: https://a.example\n"
            "Content: first line\nsecond line\n\nTitle: B\nURL: https://b.example\nContent: b")
    out = ws.parse_search_text(text)
    assert out["answer"] == "It is open."
    assert [r["url"] for r in out["results"]] == ["https://a.example", "https://b.example"]
    assert out["results"][0]["content"].strip() == "first line\nsecond line"


def test_web_search_uses_mcp_and_strips_personal_data(monkeypatch):
    seen = {}

    async def fake(query, max_results):
        seen["query"] = query
        return {"results": [{"title": "T", "url": "https://a.example", "content": "c"}]}

    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setattr(mcp_client, "tavily_search", fake)
    out = asyncio.run(ws.web_search("outage 10115 Berlin anna@example.com", caller="test"))
    assert out["ok"] and out["via"] == "mcp" and out["results"][0]["snippet"] == "c"
    assert "@" not in seen["query"]


def test_web_search_falls_back_to_rest(monkeypatch):
    async def down(query, max_results):
        raise mcp_client.McpUnavailable("down")

    async def rest(key, query, max_results):
        return {"answer": "a", "results": []}

    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setattr(mcp_client, "tavily_search", down)
    monkeypatch.setattr(ws, "_search_rest", rest)
    assert asyncio.run(ws.web_search("cafe", caller="test"))["via"] == "rest"


def test_web_search_has_a_budget_per_caller(monkeypatch):
    async def fake(query, max_results):
        return {"results": []}

    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setattr(mcp_client, "tavily_search", fake)
    monkeypatch.setattr(ws, "WEB_SEARCH_PER_CALLER", RateLimiter(2, 3600))
    oks = [asyncio.run(ws.web_search(f"outage {i} berlin", caller="rsv-a"))["ok"] for i in range(3)]
    assert oks == [True, True, False]
    assert asyncio.run(ws.web_search("outage 9 berlin", caller="rsv-b"))["ok"]   # another guest: own budget


def test_clickhouse_query_rows(monkeypatch):
    async def call(tool, args):
        assert tool == "run_query"
        return {"columns": ["a", "b"], "rows": [[1, "x"]]}

    monkeypatch.setattr(mcp_client.clickhouse, "call", call)
    assert asyncio.run(mcp_client.clickhouse_query("SELECT 1")) == [{"a": 1, "b": "x"}]


def test_clickhouse_read_falls_back_only_when_mcp_is_down(monkeypatch):
    store = ClickHouseStore(ClickHouseSettings.from_env())
    monkeypatch.setattr(store, "query", lambda sql: [{"a": 1}])

    async def down(sql):
        raise mcp_client.McpUnavailable("down")

    async def bad_sql(sql):
        raise mcp_client.McpToolError("bad sql")

    monkeypatch.setattr(mcp_client, "clickhouse_query", down)
    assert asyncio.run(store.read("SELECT 1")) == ([{"a": 1}], "direct")
    monkeypatch.setattr(mcp_client, "clickhouse_query", bad_sql)
    with pytest.raises(mcp_client.McpToolError):
        asyncio.run(store.read("SELECT 1"))


def test_clickhouse_server_is_read_only():
    assert mcp_client.clickhouse_env()["CLICKHOUSE_ALLOW_WRITE_ACCESS"] == "false"
