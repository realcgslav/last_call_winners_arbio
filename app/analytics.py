"""ClickHouse analytics: the whole data pack as tables, plus every live Mia event, plus ready-made analytics queries.

SQLite (app/ticket_service.py) stays the store for live operations. ClickHouse is the analytics copy:

- pack_* tables: every file in data/ (and HOW_WE_WORK.md / SITUATIONS.md), reloaded on start.
  JSON records are flattened (guest.composition.adults -> guest_composition_adults), lists of objects
  become child tables (conversations -> pack_conversations__messages, linked by _parent_id), and every
  row keeps its original JSON in _doc.
- mia_events: append-only log of every OpsEventHub event (tickets, Decision 1, actions, messages). Never dropped.

Reads go through the ClickHouse MCP server (app/mcp_client.py), which is read-only. Creating tables, loading the
data pack and inserting events need writes and bulk inserts, so they use clickhouse-connect.

Turned off when CLICKHOUSE_HOST is empty, so tests and offline demos run without it, and when a remote host would be
reached over plain HTTP (CLICKHOUSE_SECURE=0 is for this machine only, unless CLICKHOUSE_ALLOW_PLAINTEXT=1).
  python -m app.analytics          loads the data pack once from the command line
"""

from __future__ import annotations

import asyncio
import time
import csv
import ipaddress
import json
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.arbio_data import DATA_DIR
from app.config import BASE_DIR  # also loads .env

EXTRA_DOCS = [BASE_DIR / "HOW_WE_WORK.md", BASE_DIR / "SITUATIONS.md"]
ID_KEYS = ("resourceId", "_id", "id", "jobId")
EVENTS_TABLE = "mia_events"


# ---------- settings ----------

@dataclass(frozen=True)
class ClickHouseSettings:
    host: str
    port: int
    user: str
    password: str
    database: str
    secure: bool
    load_data_on_start: bool
    load_pii: bool = False      # guest names/emails/phones are pseudonymised unless CLICKHOUSE_LOAD_PII=1
    allow_plaintext: bool = False   # CLICKHOUSE_ALLOW_PLAINTEXT=1: plain HTTP to a remote host anyway

    def __repr__(self) -> str:  # never print the password
        return f"ClickHouseSettings(host={self.host!r}, port={self.port}, user={self.user!r}, database={self.database!r})"

    @property
    def plaintext_refused(self) -> bool:
        """Plain HTTP to another machine would carry the password and guest data unencrypted: refused unless
        CLICKHOUSE_SECURE=1 (TLS) or the explicit CLICKHOUSE_ALLOW_PLAINTEXT=1. This machine may use plain HTTP."""
        return bool(self.host) and not self.secure and not self.allow_plaintext and not _is_loopback(self.host)

    @property
    def enabled(self) -> bool:
        return bool(self.host) and not self.plaintext_refused

    @classmethod
    def from_env(cls) -> ClickHouseSettings:
        secure = os.getenv("CLICKHOUSE_SECURE", "0").strip().lower() in ("1", "true", "yes")
        return cls(
            host=os.getenv("CLICKHOUSE_HOST", "").strip(),
            port=int(os.getenv("CLICKHOUSE_PORT", "8443" if secure else "8123")),
            user=os.getenv("CLICKHOUSE_USER", "default").strip(),
            password=os.getenv("CLICKHOUSE_PASSWORD", ""),
            database=os.getenv("CLICKHOUSE_DATABASE", "arbio").strip() or "arbio",
            secure=secure,
            load_data_on_start=os.getenv("CLICKHOUSE_LOAD_DATA_ON_START", "1").strip() not in ("0", "false", "no"),
            load_pii=os.getenv("CLICKHOUSE_LOAD_PII", "0").strip().lower() in ("1", "true", "yes"),
            allow_plaintext=os.getenv("CLICKHOUSE_ALLOW_PLAINTEXT", "0").strip().lower() in ("1", "true", "yes"),
        )


def _is_loopback(host: str) -> bool:
    host = host.strip().strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ---------- masking: what may go into the (cloud) analytics copy ----------

SECRET_KEYS = {"code", "defaultcode", "pin", "password", "smart_lock_pin", "wifi_password", "accesscode", "passcode"}
PII_KEYS = {"email", "phone", "fullname", "firstname", "lastname", "birthdate", "dateofbirth", "guest_name",
            "guest_email", "guest_phone", "documentnumber", "passportnumber"}


def _pseudo(v: Any) -> str:
    """Keyed pseudonym (HMAC with ARBIO_LINK_SECRET): stable joins in analytics, not reversible by a name dictionary."""
    import hashlib
    import hmac
    from app.security import LINK_SECRET
    return "pii:" + hmac.new(LINK_SECRET.encode(), str(v).encode(), hashlib.sha256).hexdigest()[:12]


def scrub_record(obj: Any, pii: bool = False, _depth: int = 0) -> Any:
    """Door codes and passwords always masked; guest names/emails/phones pseudonymised unless pii=True.
    Free text keeps its meaning but codes (and, without pii, guests' names, emails and phone numbers) are withheld."""
    from app.security import EMAIL_RE, PHONE_RE, redact_codes, scrub_text
    if _depth > 40:
        return None
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in SECRET_KEYS and v not in (None, ""):
                out[k] = "***"
            elif not pii and kl in PII_KEYS and v not in (None, ""):
                out[k] = _pseudo(v)
            else:
                out[k] = scrub_record(v, pii, _depth + 1)
        return out
    if isinstance(obj, list):
        return [scrub_record(v, pii, _depth + 1) for v in obj]
    if isinstance(obj, str):
        t = redact_codes(obj)
        if not pii:
            # Free text (messages, case descriptions, handoff summaries) names guests too: they go, with contacts.
            t = PHONE_RE.sub("[phone]", EMAIL_RE.sub("[email]", scrub_text(t)))
        return t
    return obj


def _register_pack_codes() -> None:
    """Loads the pack once so every door/key-box code is registered for redaction. Fails closed: if the pack
    cannot be read, nothing is loaded into ClickHouse rather than loading it with codes unmasked."""
    from app import arbio_data
    if arbio_data.available():
        arbio_data._pack()


# ---------- data pack -> tables (pure functions, no ClickHouse needed) ----------

def _ident(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


_PLAIN_IDENT = re.compile(r"[A-Za-z0-9_]+")


def quote_ident(*parts: str) -> str:
    """A backquoted (qualified) ClickHouse name such as `arbio`.`mia_events`. Each part must be a plain identifier
    (letters, digits, underscores), else ValueError: a name can never change the statement it is put into."""
    for part in parts:
        if not _PLAIN_IDENT.fullmatch(part or ""):
            raise ValueError(f"not a plain identifier: {part!r}")
    return ".".join(f"`{part}`" for part in parts)


def _record_id(rec: dict[str, Any]) -> str:
    for k in ID_KEYS:
        if rec.get(k) is not None:
            return str(rec[k])
    return ""


def _is_object_list(v: Any) -> bool:
    return isinstance(v, list) and bool(v) and all(isinstance(x, dict) for x in v)


def flatten(rec: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Nested objects become prefix_key columns; lists stay whole (stored as JSON text)."""
    out: dict[str, Any] = {}
    for k, v in rec.items():
        col = _ident(f"{prefix}{k}")
        if isinstance(v, dict) and v:
            out.update(flatten(v, f"{col}_"))
        else:
            out[col] = v
    return out


def collections_from_file(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Top-level records per collection. A JSON object holding lists of objects (smart_locks.json)
    gives one collection per list; any other object is a single row."""
    stem = _ident(path.stem.lstrip("_") or path.stem).lower()
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return {stem: [r if isinstance(r, dict) else {"value": r} for r in data]}
        if isinstance(data, dict):
            lists = {k: v for k, v in data.items() if _is_object_list(v)}
            if lists:
                return {f"{stem}_{_ident(k).lower()}": v for k, v in lists.items()}
            return {stem: [data]}
        return {stem: [{"value": data}]}
    if suffix == ".jsonl":
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        return {stem: [r if isinstance(r, dict) else {"value": r} for r in rows]}
    if suffix == ".csv":
        with path.open(encoding="utf-8", newline="") as f:
            return {stem: list(csv.DictReader(f))}
    return {}


def build_tables(collections: dict[str, list[dict[str, Any]]]) -> dict[str, list[dict[str, Any]]]:
    """Flattened rows per table name, with lists of objects split into child tables."""
    tables: dict[str, list[dict[str, Any]]] = {}
    for coll, records in collections.items():
        parent_rows = tables.setdefault(f"pack_{coll}", [])
        for rec in records:
            pid = _record_id(rec)
            row = flatten(rec)
            row["_doc"] = rec
            parent_rows.append(row)
            for key, val in rec.items():
                if not _is_object_list(val):
                    continue
                child_rows = tables.setdefault(f"pack_{coll}__{_ident(key).lower()}", [])
                for pos, child in enumerate(val):
                    crow = flatten(child)
                    crow.update(_parent_id=pid, _position=pos, _doc=child)
                    child_rows.append(crow)
    return tables


def infer_columns(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Column -> ClickHouse type. All Nullable: Bool, Float64 or String (objects/lists as JSON text)."""
    seen: dict[str, list[Any]] = {}
    for r in rows:
        for k, v in r.items():
            seen.setdefault(k, [])
            if v is not None:
                seen[k].append(v)
    cols: dict[str, str] = {}
    for k, vals in seen.items():
        if k == "_position":
            cols[k] = "UInt32"
        elif k in ("_doc", "_parent_id"):
            cols[k] = "String"
        elif vals and all(isinstance(v, bool) for v in vals):
            cols[k] = "Nullable(Bool)"
        elif vals and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
            cols[k] = "Nullable(Float64)"
        else:
            cols[k] = "Nullable(String)"
    return cols


def _cell(v: Any, ch_type: str) -> Any:
    if v is None:
        return "" if ch_type == "String" else None
    if ch_type == "UInt32":
        return int(v)
    if "Float64" in ch_type:
        return float(v)
    if "Bool" in ch_type:
        return bool(v)
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, default=str)


def load_data_pack(data_dir: Path = DATA_DIR, extra_docs: list[Path] = EXTRA_DOCS,
                   pii: bool | None = None) -> dict[str, list[dict[str, Any]]]:
    """All tables to load: structured files, plus every text document as a row of pack_documents. Masked (scrub_record)."""
    if pii is None:
        pii = ClickHouseSettings.from_env().load_pii
    _register_pack_codes()
    collections: dict[str, list[dict[str, Any]]] = {}
    docs: list[dict[str, Any]] = []
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.suffix.lower() in (".json", ".jsonl", ".csv"):
            for name, recs in collections_from_file(path).items():
                collections.setdefault(name, []).extend(recs)
        elif path.suffix.lower() in (".md", ".txt"):
            docs.append({"name": str(path.relative_to(data_dir.parent)), "content": path.read_text(encoding="utf-8")})
    for path in extra_docs:
        if path.is_file():
            docs.append({"name": path.name, "content": path.read_text(encoding="utf-8")})
    collections = {k: scrub_record(v, pii) for k, v in collections.items()}
    docs = scrub_record(docs, pii)
    tables = build_tables(collections)
    if docs:
        tables["pack_documents"] = docs
    return tables


# ---------- ClickHouse store ----------

EVENTS_DDL = f"""
CREATE TABLE IF NOT EXISTS {EVENTS_TABLE} (
    ts DateTime64(3, 'UTC'),
    type LowCardinality(String),
    call_id String,
    booking_code String,
    ticket_id String,
    priority LowCardinality(String),
    path LowCardinality(String),
    status LowCardinality(String),
    escalated UInt8,
    latency_ms UInt32,
    payload String
) ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (type, ts)
"""


def event_row(event: dict[str, Any], pii: bool = False) -> list[Any]:
    p = scrub_record(event.get("payload") or {}, pii)
    ts = str(event.get("timestamp") or "").replace("Z", "+00:00")
    try:
        when = datetime.fromisoformat(ts)
    except ValueError:
        when = datetime.now(timezone.utc)
    return [
        when,
        str(event.get("type") or ""),
        str(p.get("call_id") or ""),
        str(p.get("booking_code") or ""),
        str(p.get("ticket_id") or (p.get("id") if str(p.get("id", "")).startswith("TKT-") else "") or ""),
        str(p.get("recommended_priority") or p.get("priority") or ""),
        str(p.get("recommended_path") or p.get("resolution_path") or ""),
        str(p.get("status") or ""),
        int(bool(p.get("should_escalate") or p.get("escalated_to_human"))),
        int(p.get("latency_ms") or 0),
        json.dumps(p, ensure_ascii=False, default=str),
    ]


EVENT_COLUMNS = ["ts", "type", "call_id", "booking_code", "ticket_id", "priority", "path", "status",
                 "escalated", "latency_ms", "payload"]


class ClickHouseStore:
    def __init__(self, settings: ClickHouseSettings) -> None:
        self.settings = settings
        self._client = None
        self._lock = threading.Lock()

    def connect(self):
        """Connects, creating the database if it doesn't exist, then the events table."""
        if self._client is not None:
            return self._client
        import clickhouse_connect

        s = self.settings
        common = dict(host=s.host, port=s.port, username=s.user, password=s.password, secure=s.secure,
                      autogenerate_session_id=False, connect_timeout=10)
        bootstrap = clickhouse_connect.get_client(database="default", **common)
        bootstrap.command(f"CREATE DATABASE IF NOT EXISTS {quote_ident(_ident(s.database))}")
        bootstrap.close()
        client = clickhouse_connect.get_client(database=_ident(s.database), **common)
        client.command(EVENTS_DDL)
        self._client = client
        return client

    def load_data_pack(self) -> dict[str, int]:
        """Drops and recreates every pack_* table from data/. Returns rows per table."""
        tables = load_data_pack(pii=self.settings.load_pii)
        loaded_at = datetime.now(timezone.utc)
        counts: dict[str, int] = {}
        with self._lock:
            client = self.connect()
            for name, rows in tables.items():
                cols = infer_columns(rows)
                cols["_loaded_at"] = "DateTime('UTC')"
                ddl_cols = ", ".join(f"{quote_ident(c)} {t}" for c, t in cols.items())
                client.command(f"DROP TABLE IF EXISTS {quote_ident(name)}")
                client.command(f"CREATE TABLE {quote_ident(name)} ({ddl_cols}) ENGINE = MergeTree ORDER BY tuple()")
                names = list(cols)
                data = [[loaded_at if c == "_loaded_at" else _cell(r.get(c), cols[c]) for c in names] for r in rows]
                if data:
                    client.insert(name, data, column_names=names)
                counts[name] = len(data)
        return counts

    def insert_events(self, events: list[dict[str, Any]]) -> None:
        with self._lock:
            self.connect().insert(EVENTS_TABLE, [event_row(e, self.settings.load_pii) for e in events], column_names=EVENT_COLUMNS)

    def query(self, sql: str) -> list[dict[str, Any]]:
        with self._lock:
            res = self.connect().query(sql)
        return [dict(zip(res.column_names, row, strict=True)) for row in res.result_rows]

    async def read(self, sql: str) -> tuple[list[dict[str, Any]], str]:
        """Rows through the read-only ClickHouse MCP server, or directly when that server is not available."""
        from app import mcp_client
        try:
            return await mcp_client.clickhouse_query(sql), "mcp"
        except mcp_client.McpUnavailable:
            return await asyncio.to_thread(self.query, sql), "direct"

    async def analytics(self) -> dict[str, Any]:
        out: dict[str, Any] = {"enabled": True, "database": self.settings.database, "via": "mcp", "sections": {}}
        for section, queries in ANALYTICS_QUERIES.items():
            block: dict[str, Any] = {}
            for name, sql in queries.items():
                try:
                    block[name], via = await self.read(sql.replace("{db}", _ident(self.settings.database)))
                    if via != "mcp":
                        out["via"] = via
                except Exception as exc:  # a missing column or empty table must not break the page
                    from app.security import log_exception
                    block[name] = {"error": f"query failed (ref {log_exception('analytics ' + name, exc)})"}
            out["sections"][section] = block
        return out


# ---------- analytics queries ----------

_ACTIVE = "lifecycleState NOT IN ('cancelled', 'expired', 'no_show')"
_NIGHTS = "dateDiff('day', parseDateTimeBestEffortOrNull(arrivalDate), parseDateTimeBestEffortOrNull(departureDate))"

ANALYTICS_QUERIES: dict[str, dict[str, str]] = {
    "data_pack": {
        "tables": "SELECT name AS table, total_rows AS rows FROM system.tables "
                  "WHERE database = '{db}' AND name LIKE 'pack_%' ORDER BY name",
        "reservations_by_channel": f"""
            SELECT channelName AS channel, count() AS reservations,
                   round(sum(totalPrice), 2) AS revenue_eur,
                   round(avg(pricing_nightlyRate), 2) AS avg_nightly_eur,
                   round(sum(pricing_channelPricing_commissionAmount), 2) AS commission_eur,
                   round(sum({_NIGHTS}) / count(), 2) AS avg_nights
            FROM pack_reservations WHERE {_ACTIVE}
            GROUP BY channel ORDER BY revenue_eur DESC""",
        "reservations_by_state": """
            SELECT lifecycleState AS state, paymentState AS payment, count() AS reservations
            FROM pack_reservations GROUP BY state, payment ORDER BY reservations DESC""",
        "unit_performance": f"""
            SELECT u.profile_name AS unit, count() AS stays, sum({_NIGHTS}) AS nights,
                   round(sum(r.totalPrice), 2) AS revenue_eur, any(u.avgRating) AS avg_rating
            FROM pack_reservations AS r
            LEFT JOIN pack_units AS u ON r.unitResourceId = u.resourceId
            WHERE r.{_ACTIVE}
            GROUP BY unit ORDER BY revenue_eur DESC""",
        "guests_by_country": """
            SELECT guest_country AS country, count() AS reservations,
                   round(avg(guest_composition_numberOfGuests), 2) AS avg_party
            FROM pack_reservations GROUP BY country ORDER BY reservations DESC LIMIT 15""",
        "cleaning_and_repairs": """
            SELECT department, status, count() AS jobs
            FROM pack_cleaning_and_repairs GROUP BY department, status ORDER BY department, status""",
        "lock_health": """
            SELECT name, provider, status, batteryLevel AS battery, lastSeenAt AS last_seen
            FROM pack_smart_locks_devices ORDER BY batteryLevel IS NULL, batteryLevel""",
        "guest_messages": """
            SELECT countIf(isIncoming) AS from_guests, countIf(NOT isIncoming AND isAutomation) AS automated,
                   countIf(NOT isIncoming AND NOT isAutomation) AS from_team, count() AS total
            FROM pack_conversations__messages""",
        "people_by_type": "SELECT type, count() AS people FROM pack_people GROUP BY type ORDER BY people DESC",
    },
    "live_mia": {
        "events_by_type": f"""
            SELECT type, count() AS events, max(ts) AS last_seen
            FROM {EVENTS_TABLE} GROUP BY type ORDER BY events DESC""",
        "decision1_by_path": f"""
            SELECT path, priority, count() AS decisions, sum(escalated) AS escalations,
                   round(100 * avg(escalated), 1) AS escalation_pct,
                   quantile(0.5)(latency_ms) AS p50_ms, quantile(0.95)(latency_ms) AS p95_ms
            FROM {EVENTS_TABLE} WHERE type = 'decision.evaluated'
            GROUP BY path, priority ORDER BY decisions DESC""",
        "escalation_triggers": f"""
            SELECT arrayJoin(JSONExtract(payload, 'escalation_triggers', 'Array(String)')) AS trigger, count() AS times
            FROM {EVENTS_TABLE} WHERE type = 'decision.evaluated'
            GROUP BY trigger ORDER BY times DESC""",
        "cases_opened_by_path": f"""
            SELECT path, priority, uniqExact(ticket_id) AS cases
            FROM {EVENTS_TABLE} WHERE type = 'ticket.created'
            GROUP BY path, priority ORDER BY cases DESC""",
        "handoffs_to_people": f"""
            SELECT JSONExtractString(payload, 'assigned_team') AS queue,
                   JSONExtractString(payload, 'assigned_agent') AS person, uniqExact(ticket_id) AS cases
            FROM {EVENTS_TABLE} WHERE type = 'ticket.escalated'
            GROUP BY queue, person ORDER BY cases DESC""",
        "ops_actions": f"""
            SELECT JSONExtractString(payload, 'action') AS action, count() AS runs,
                   countIf(JSONExtractBool(payload, 'ok')) AS succeeded
            FROM {EVENTS_TABLE} WHERE type = 'ops.action_executed'
            GROUP BY action ORDER BY runs DESC""",
        "events_per_hour": f"""
            SELECT toStartOfHour(ts) AS hour, count() AS events,
                   countIf(type = 'decision.evaluated') AS decisions, countIf(type = 'ticket.escalated') AS escalations
            FROM {EVENTS_TABLE} WHERE ts > now() - INTERVAL 2 DAY
            GROUP BY hour ORDER BY hour""",
        "cases_by_booking": f"""
            SELECT e.booking_code AS booking, uniqExact(e.ticket_id) AS cases, sum(e.escalated) AS escalated_events
            FROM {EVENTS_TABLE} AS e
            WHERE e.type IN ('ticket.created', 'ticket.updated', 'ticket.escalated') AND e.booking_code != ''
            GROUP BY booking ORDER BY cases DESC LIMIT 20""",
    },
}


# ---------- live event sink ----------

NOT_STORED = {"analytics.batch"}                 # the sink's own report: storing it would feed itself forever
NO_TEXT_TYPES = {"call.turn", "call.note"}       # conversation telemetry for /tech: counts and timings only


def sink_view(event: dict[str, Any]) -> dict[str, Any] | None:
    """What the sink stores of a hub event: None to skip it; conversation text never reaches ClickHouse."""
    if event.get("type") in NOT_STORED:
        return None
    if event.get("type") in NO_TEXT_TYPES:
        p = {k: v for k, v in (event.get("payload") or {}).items() if k != "text"}
        return {**event, "payload": p}
    return event


class ClickHouseEventSink:
    """Subscribes to the OpsEventHub and inserts events into ClickHouse in batches, off the event loop.
    After each insert it reports {rows, ms} as analytics.batch (shown on /tech; never stored itself)."""

    def __init__(self, store: ClickHouseStore, hub, batch_seconds: float = 1.0) -> None:
        self.store, self.hub = store, hub
        self.queue = hub.subscribe(maxsize=10_000, lasting=True)   # a burst costs old events, never the sink
        self.batch_seconds = batch_seconds

    async def run(self) -> None:
        while True:
            batch = [await self.queue.get()]
            await asyncio.sleep(self.batch_seconds)
            while not self.queue.empty():
                batch.append(self.queue.get_nowait())
            await self.flush(batch)

    async def flush(self, batch: list[dict[str, Any]]) -> None:
        rows = [v for v in map(sink_view, batch) if v is not None]
        if not rows:
            return
        try:
            t0 = time.monotonic()
            await asyncio.to_thread(self.store.insert_events, rows)
            await self.hub.publish("analytics.batch", {"rows": len(rows), "ms": int((time.monotonic() - t0) * 1000)})
        except Exception as exc:  # ClickHouse down must never affect a live call
            from app.security import log_exception
            print(f"[clickhouse] dropped {len(rows)} events (ref {log_exception('clickhouse insert', exc)})", flush=True)


async def start_clickhouse(hub) -> ClickHouseStore | None:
    """Called at app startup. Subscribes first so no event is missed while the data pack loads."""
    settings = ClickHouseSettings.from_env()
    if settings.plaintext_refused:
        print(f"[clickhouse] {settings.host} is not this machine and CLICKHOUSE_SECURE is off: plain HTTP refused, "
              "analytics off. Set CLICKHOUSE_SECURE=1 (or CLICKHOUSE_ALLOW_PLAINTEXT=1 on a trusted network).", flush=True)
        return None
    if not settings.enabled:
        print("[clickhouse] CLICKHOUSE_HOST not set: analytics off", flush=True)
        return None
    store = ClickHouseStore(settings)
    sink = ClickHouseEventSink(store, hub)

    async def boot() -> None:
        try:
            await asyncio.to_thread(store.connect)
            print(f"[clickhouse] connected to {settings.host}:{settings.port}, database '{settings.database}'", flush=True)
            # Only now: the MCP server's default database must exist before it connects.
            from app import agent_insights, mcp_client

            async def start_mcp() -> None:
                await mcp_client.warm_up(mcp_client.clickhouse)
                await agent_insights.setup(store)

            if mcp_client.clickhouse_configured():   # CLICKHOUSE_MCP=0: reads go direct, Mia has no case patterns
                mcp_start = asyncio.create_task(start_mcp())  # noqa: F841  (keeps the reference; boot() never returns)
            if settings.load_data_on_start:
                counts = await asyncio.to_thread(store.load_data_pack)
                print(f"[clickhouse] data pack loaded: {sum(counts.values())} rows in {len(counts)} tables", flush=True)
        except Exception as exc:
            from app.security import log_exception
            print(f"[clickhouse] setup failed, Mia keeps running (ref {log_exception('clickhouse setup', exc)})", flush=True)
        await sink.run()

    asyncio.get_running_loop().create_task(boot())
    return store


if __name__ == "__main__":
    st = ClickHouseStore(ClickHouseSettings.from_env())
    if not st.settings.enabled:
        raise SystemExit("Set CLICKHOUSE_HOST in .env first (a remote host needs CLICKHOUSE_SECURE=1).")
    for table, n in st.load_data_pack().items():
        print(f"{table:45s} {n:6d} rows")
