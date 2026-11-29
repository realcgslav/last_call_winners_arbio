"""MCP connections: Tavily (remote, streamable HTTP) and ClickHouse (local subprocess, stdio).

Each server has one long-lived session, opened on first use (or at startup) and reopened after a drop.
The session lives in its own task because the MCP transports must be entered and left in the same task.

Production rules (all configured by env vars, see .env.example):
- Off by default: Tavily MCP runs only when TAVILY_API_KEY is set (TAVILY_MCP=0 turns it off, then REST is used);
  the ClickHouse MCP servers run only when CLICKHOUSE_HOST is set (CLICKHOUSE_MCP=0 turns them off). Unconfigured,
  every call raises McpUnavailable at once and the callers fall back (REST search, direct read, no case patterns).
- Every connect and every call has a timeout, and a failing server is not retried for RETRY_AFTER_SECONDS, so a
  slow or broken MCP server never blocks a live call.
- Only allow-listed tools can be called (ALLOWED_TOOLS); the model never names an MCP tool or writes SQL itself.
- Tool results are untrusted data: callers scrub them (app.security.scrub / neutralise_markers) before any model sees
  them. Errors are scrubbed of secrets before they are logged or shown to staff.
- Tenant isolation: no MCP call carries a booking id or guest data. Web queries are checked against the
  conversation's own personal values (app.web_search); Mia's ClickHouse user may only read one anonymous view.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import sys
import time
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx

import logging

from app.config import BASE_DIR  # noqa: F401  (also loads .env)

log = logging.getLogger("arbio.mcp")

TAVILY_MCP_URL = "https://mcp.tavily.com/mcp/"
CLICKHOUSE_MCP_PACKAGE = "mcp-clickhouse==0.7.0"
RETRY_AFTER_SECONDS = 30
# The only MCP tools this app ever calls, per server. Anything else is refused before it reaches the server.
ALLOWED_TOOLS = {
    "tavily": {"tavily_search", "tavily-search"},
    "clickhouse": {"run_query"},
    "clickhouse_agent": {"run_query"},
}


def _off(flag: str) -> bool:
    return os.getenv(flag, "1").strip().lower() in ("0", "false", "no", "off")


def tavily_configured() -> bool:
    return bool(os.getenv("TAVILY_API_KEY", "").strip()) and not _off("TAVILY_MCP")


def clickhouse_configured() -> bool:
    from app.analytics import ClickHouseSettings
    return ClickHouseSettings.from_env().enabled and not _off("CLICKHOUSE_MCP")   # same TLS rule as the app's own client


def _scrub(text: str | None) -> str | None:
    if text is None:
        return None
    from app.security import scrub_secrets
    return scrub_secrets(text)[:300]


class McpUnavailable(Exception):
    """The server is not configured, cannot be reached or did not answer in time."""


class McpToolError(Exception):
    """The server answered, and the tool reported an error (e.g. bad SQL)."""


def _reason(exc: BaseException) -> str:
    """The real cause inside the exception groups the MCP transports raise."""
    while getattr(exc, "exceptions", None):
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


def _retrieve(fut: asyncio.Future) -> None:
    """Marks a failed future as seen, so asyncio does not warn when nobody waits for it any more."""
    if not fut.cancelled():
        fut.exception()


def result_payload(result: Any) -> Any:
    """A tool result as Python data: JSON text is parsed, any other text is returned as is."""
    text = "\n".join(c.text for c in (result.content or []) if getattr(c, "type", "") == "text")[:2_000_000]
    if result.isError:
        raise McpToolError(text or "tool error")
    if not text and getattr(result, "structuredContent", None):
        return result.structuredContent
    try:
        return json.loads(text)
    except ValueError:
        return text


class McpConnection:
    def __init__(self, name: str, opener: Callable[[], Any], *, connect_timeout: float, call_timeout: float,
                 configured: Callable[[], bool] = lambda: True) -> None:
        self.name, self.opener = name, opener   # opener() -> async context manager yielding (read, write)
        self.configured = configured
        self.connect_timeout, self.call_timeout = connect_timeout, call_timeout
        self.tools: list[str] = []
        self.last_error: str | None = None
        self._session: Any = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._retry_at = 0.0

    @property
    def connected(self) -> bool:
        return self._session is not None

    def status(self) -> dict[str, Any]:
        return {"configured": self.configured(), "connected": self.connected, "tools": self.tools,
                "allowed": sorted(ALLOWED_TOOLS.get(self.name, ())), "error": _scrub(self.last_error)}

    async def _own(self, ready: asyncio.Future, stop: asyncio.Event) -> None:
        try:
            from mcp import ClientSession

            async with self.opener() as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = [t.name for t in (await session.list_tools()).tools]
                    if not ready.done():
                        ready.set_result((session, tools))
                    await stop.wait()
        except asyncio.CancelledError:
            if not ready.done():
                ready.set_exception(McpUnavailable("connection cancelled"))
            raise
        except BaseException as exc:
            self.last_error = _reason(exc)
            if not ready.done():
                ready.set_exception(McpUnavailable(self.last_error))
        finally:
            if self._task is asyncio.current_task():   # a newer connection must not be cleared
                self._session = None

    async def connect(self) -> Any:
        if not self.configured():
            raise McpUnavailable("not configured")
        async with self._lock:
            if self._session is not None:
                return self._session
            if time.monotonic() < self._retry_at:
                raise McpUnavailable(self.last_error or "not reachable")
            ready: asyncio.Future = asyncio.get_running_loop().create_future()
            ready.add_done_callback(_retrieve)
            self._stop = asyncio.Event()
            self._task = asyncio.create_task(self._own(ready, self._stop))
            try:
                self._session, self.tools = await asyncio.wait_for(asyncio.shield(ready), self.connect_timeout)
            except asyncio.TimeoutError:
                self._task.cancel()
                self.last_error = f"no connection within {self.connect_timeout:.0f} s"
                self._retry_at = time.monotonic() + RETRY_AFTER_SECONDS
                raise McpUnavailable(self.last_error) from None
            except McpUnavailable:
                self._retry_at = time.monotonic() + RETRY_AFTER_SECONDS
                raise
            except asyncio.CancelledError:
                self._task.cancel()
                raise
            self.last_error = None
            return self._session

    async def _drop(self, session: Any) -> None:
        """Closes the connection unless another caller has already replaced it."""
        async with self._lock:
            if self._session is session and session is not None:
                self._session = None
                self._stop.set()

    async def call(self, tool: str, args: dict[str, Any]) -> Any:
        """Calls an allow-listed tool (read-only ones only, as a dropped connection is retried once)."""
        if tool not in ALLOWED_TOOLS.get(self.name, set()):
            raise McpToolError(f"tool {tool!r} is not allowed on {self.name}")
        for attempt in (1, 2):
            session = await self.connect()
            try:
                result = await asyncio.wait_for(session.call_tool(tool, args), self.call_timeout)
                return result_payload(result)
            except McpToolError:
                raise
            except asyncio.TimeoutError:
                await self._drop(session)
                self.last_error = f"{tool} did not answer within {self.call_timeout:.0f} s"
                raise McpUnavailable(self.last_error) from None
            except Exception as exc:
                await self._drop(session)
                self.last_error = _reason(exc)
                if attempt == 2:
                    raise McpUnavailable(self.last_error) from exc
        raise AssertionError("unreachable")

    async def close(self) -> None:
        task = self._task
        await self._drop(self._session)
        if task and not task.done():
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError, Exception):
                await asyncio.wait_for(task, 5)


# ---------- the two servers ----------

@contextlib.asynccontextmanager
async def _open_tavily() -> AsyncIterator[tuple[Any, Any]]:
    from mcp.client.streamable_http import streamable_http_client

    # The key goes in a header, never in the URL, so it cannot end up in logs or error messages.
    headers = {"Authorization": f"Bearer {os.getenv('TAVILY_API_KEY', '').strip()}"}
    timeout = httpx.Timeout(15, read=300)   # the read side stays open between searches
    url = os.getenv("TAVILY_MCP_URL", "").strip() or TAVILY_MCP_URL
    async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=True) as client:
        async with streamable_http_client(url, http_client=client) as (read, write, _):
            yield read, write


def clickhouse_command() -> list[str]:
    """Runs in uv's own environment: mcp-clickhouse's dependencies must not mix with the app's."""
    custom = os.getenv("CLICKHOUSE_MCP_COMMAND", "").strip()
    if custom:
        return shlex.split(custom)
    return [sys.executable, "-m", "uv", "tool", "run", "--python", "3.12", "--from", CLICKHOUSE_MCP_PACKAGE, "mcp-clickhouse"]


def clickhouse_env() -> dict[str, str]:
    from app.analytics import ClickHouseSettings, _ident

    s = ClickHouseSettings.from_env()
    return {
        "CLICKHOUSE_HOST": s.host, "CLICKHOUSE_PORT": str(s.port), "CLICKHOUSE_USER": s.user,
        "CLICKHOUSE_PASSWORD": s.password, "CLICKHOUSE_DATABASE": _ident(s.database),
        "CLICKHOUSE_SECURE": "true" if s.secure else "false",
        "CLICKHOUSE_ALLOW_WRITE_ACCESS": "false",
        "CLICKHOUSE_MCP_SERVER_TRANSPORT": "stdio",
    }


@contextlib.asynccontextmanager
async def _open_clickhouse(user_env: dict[str, str] | None = None) -> AsyncIterator[tuple[Any, Any]]:
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    command, *args = clickhouse_command()
    env = {**clickhouse_env(), **(user_env or {})}
    async with stdio_client(StdioServerParameters(command=command, args=args, env=env)) as (read, write):
        yield read, write


agent_credentials: dict[str, str] | None = None   # set by app.agent_insights once the restricted user exists


def _open_clickhouse_agent() -> Any:
    if not agent_credentials:   # never falls back to the app's own user
        raise McpUnavailable("the restricted ClickHouse user is not set up")
    return _open_clickhouse(agent_credentials)


def _seconds(name: str, default: float) -> float:
    try:
        return max(1.0, float(os.getenv(name, "").strip() or default))
    except ValueError:
        return default


tavily = McpConnection("tavily", _open_tavily, connect_timeout=_seconds("TAVILY_MCP_CONNECT_TIMEOUT_S", 8),
                       call_timeout=_seconds("TAVILY_MCP_CALL_TIMEOUT_S", 10), configured=tavily_configured)
# The first start downloads the server package, hence the long connect timeout (startup only, never in a call).
clickhouse = McpConnection("clickhouse", _open_clickhouse, connect_timeout=_seconds("CLICKHOUSE_MCP_CONNECT_TIMEOUT_S", 90),
                           call_timeout=35, configured=clickhouse_configured)
# Mia's own connection: a separate process with a separate, restricted ClickHouse user (app/agent_insights.py).
clickhouse_agent = McpConnection("clickhouse_agent", _open_clickhouse_agent,
                                 connect_timeout=_seconds("CLICKHOUSE_MCP_CONNECT_TIMEOUT_S", 90), call_timeout=8,
                                 configured=clickhouse_configured)
CONNECTIONS = (tavily, clickhouse, clickhouse_agent)


async def tavily_search(query: str, max_results: int = 5) -> Any:
    await tavily.connect()
    tool = next((t for t in tavily.tools if t.replace("-", "_") == "tavily_search"), "tavily_search")
    return await tavily.call(tool, {"query": str(query)[:300], "search_depth": "basic",
                                    "max_results": max(1, min(int(max_results), 5))})


async def clickhouse_query(sql: str) -> list[dict[str, Any]]:
    return await _run_query(clickhouse, sql)


async def clickhouse_agent_query(sql: str) -> list[dict[str, Any]]:
    """Only for app.agent_insights, with constant SQL."""
    return await _run_query(clickhouse_agent, sql)


async def _run_query(conn: McpConnection, sql: str) -> list[dict[str, Any]]:
    data = await conn.call("run_query", {"query": sql})
    if not isinstance(data, dict) or "columns" not in data:
        raise McpToolError(f"Unexpected run_query result: {str(data)[:200]}")
    return [dict(zip(data["columns"], row, strict=True)) for row in data["rows"]]


async def warm_up(conn: McpConnection) -> None:
    try:
        await conn.connect()
        print(f"[mcp] {conn.name} connected, tools: {', '.join(conn.tools)}", flush=True)
    except Exception as exc:
        print(f"[mcp] {conn.name} not available: {_scrub(str(exc))}", flush=True)
