"""Mia's only access to ClickHouse: anonymous totals per problem type, over MCP.

Even a manipulated or malfunctioning Mia cannot reach another guest's data this way:
- She chooses a problem type from a fixed list. She never writes SQL and no free text reaches the database.
- Every statement is built from constants: names go through quote_ident (plain identifiers only) and the one
  value (the agent user's password hash) is a bound parameter.
- The MCP server runs as its own ClickHouse user, whose single grant is SELECT on one view.
- The view has no names, bookings, flats, texts or codes. A problem type with fewer than MIN_BOOKINGS different
  bookings is left out, and numbers are rounded, so one guest's case cannot be read out of them.
- Only numbers leave this module, never text from the database.
- It fails closed: the tool stays off until the grants are verified and a read of the events table was refused.
  There is no fallback to the app's own ClickHouse user.
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from typing import Any

from app import mcp_client
from app.analytics import EVENTS_TABLE, ClickHouseStore, _ident, quote_ident
from app.playbooks import PLAYBOOKS

AGENT_USER = "mia_agent"
VIEW = "agent_case_stats"
MIN_BOOKINGS = 5
DAYS = 30

VIEW_SELECT = f"""
SELECT case_path AS problem_type,
       intDiv(count(), 5) * 5 AS cases,
       toUInt8(round(10 * avg(is_resolved)) * 10) AS resolved_pct,
       toUInt8(round(10 * avg(is_escalated)) * 10) AS to_person_pct,
       toUInt8(round(10 * avg(is_urgent)) * 10) AS urgent_pct
FROM (
    SELECT booking_code AS booking, ticket_id AS ticket,
           argMax(path, ts) AS case_path,
           argMax(status, ts) = 'resolved' AS is_resolved,
           max(escalated) AS is_escalated,
           argMax(priority, ts) IN ('P0_critical', 'P1_urgent') AS is_urgent
    FROM {{events}}
    WHERE type IN ('ticket.created', 'ticket.updated', 'ticket.escalated')
      AND ticket_id != '' AND booking_code NOT IN ('', 'UNVERIFIED-CALLER')
      AND ts > now() - INTERVAL {DAYS} DAY
    GROUP BY booking, ticket
)
GROUP BY case_path
HAVING uniqExact(booking) >= {MIN_BOOKINGS}
"""

_ready = False
_database = ""
_reconnect: asyncio.Task | None = None


def grants_are_minimal(grants: list[str], database: str) -> bool:
    """True only for exactly one grant: SELECT on the view."""
    cleaned = [g.replace("`", "").strip() for g in grants]
    return cleaned == [f"GRANT SELECT ON {database}.{VIEW} TO {AGENT_USER}"]


def provision(store: ClickHouseStore) -> dict[str, str]:
    """Creates the view and a fresh agent user that may read only the view. Returns its MCP server environment."""
    db = _ident(store.settings.database)
    view, events = quote_ident(db, VIEW), quote_ident(db, EVENTS_TABLE)
    password = secrets.token_urlsafe(32)   # new on every start, never stored
    digest = hashlib.sha256(password.encode()).hexdigest()
    with store._lock:
        client = store.connect()
        client.command(f"CREATE OR REPLACE VIEW {view} DEFINER = CURRENT_USER SQL SECURITY DEFINER AS "
                       + VIEW_SELECT.replace("{events}", events))
        # Recreated, so grants or roles someone added earlier do not survive.
        client.command(f"DROP USER IF EXISTS {AGENT_USER}")
        client.command(f"CREATE USER {AGENT_USER} IDENTIFIED WITH sha256_hash BY %(digest)s DEFAULT ROLE NONE",
                       parameters={"digest": digest})
        client.command(f"GRANT SELECT ON {view} TO {AGENT_USER}")
        grants = [str(row[0]) for row in client.query(f"SHOW GRANTS FOR {AGENT_USER}").result_rows]
    if not grants_are_minimal(grants, db):
        raise RuntimeError(f"unexpected grants for {AGENT_USER}: {grants}")
    return {"CLICKHOUSE_USER": AGENT_USER, "CLICKHOUSE_PASSWORD": password}


async def verify_denied(database: str) -> None:
    """Raises unless ClickHouse itself refuses the agent user the raw events."""
    try:
        await mcp_client.clickhouse_agent_query(f"SELECT count() FROM {quote_ident(database, EVENTS_TABLE)}")
    except mcp_client.McpToolError as exc:
        if "not enough privileges" in str(exc).lower() or "ACCESS_DENIED" in str(exc):
            return
        raise RuntimeError(f"could not confirm that raw data is refused: {exc}") from exc
    raise RuntimeError("the agent user can read raw events")


async def setup(store: ClickHouseStore) -> None:
    global _ready, _database
    _ready = False
    try:
        mcp_client.agent_credentials = await asyncio.to_thread(provision, store)
        _database = _ident(store.settings.database)
        await mcp_client.clickhouse_agent.connect()
        await verify_denied(_database)
        await mcp_client.clickhouse_agent_query(f"SELECT * FROM {quote_ident(_database, VIEW)} LIMIT 1")
        _ready = True
        print("[mcp] clickhouse_agent ready: one anonymous view, raw data refused", flush=True)
    except Exception as exc:
        mcp_client.agent_credentials = None
        await mcp_client.clickhouse_agent.close()
        from app.security import scrub_secrets
        print(f"[mcp] clickhouse_agent off (Mia runs without case patterns): {scrub_secrets(str(exc))[:300]}", flush=True)


async def case_patterns(problem_type: Any) -> dict[str, Any]:
    """Anonymous totals for one problem type."""
    global _reconnect
    if not isinstance(problem_type, str) or problem_type not in PLAYBOOKS:
        return {"ok": False, "error": "Unknown problem type."}
    if not _ready:
        return {"ok": False, "error": "Case patterns are not available. Continue without them."}
    if not mcp_client.clickhouse_agent.connected:   # a call never waits for a server start
        if _reconnect is None or _reconnect.done():
            _reconnect = asyncio.create_task(mcp_client.warm_up(mcp_client.clickhouse_agent))
        return {"ok": False, "error": "Case patterns are not available right now. Continue without them."}
    try:
        # Constant SQL: the problem type is matched here, not in the query.
        rows = await mcp_client.clickhouse_agent_query(f"SELECT * FROM {quote_ident(_database, VIEW)}")
        row = next((r for r in rows if r.get("problem_type") == problem_type), None)
        if row is None:
            return {"ok": True, "enough_data": False, "note": "Too few cases for an anonymous total."}
        numbers = {k: int(row[k]) for k in ("cases", "resolved_pct", "to_person_pct", "urgent_pct")}
    except Exception as exc:   # details stay in the log: database errors are not for the model
        from app.security import log_exception
        log_exception("case patterns", exc)
        return {"ok": False, "error": "Case patterns are not available right now. Continue without them."}
    return {"ok": True, "enough_data": True, "problem_type": problem_type, "days": DAYS, **numbers,
            "note": "Rounded totals over all guests, for your own judgement only. Never quote them to the guest."}
