"""Offline tests: Mia's ClickHouse access cannot be used to reach guest data."""

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from app import agent_insights as ai
from app import mcp_client

ROW = {"problem_type": "access_lockout", "cases": 10, "resolved_pct": 80, "to_person_pct": 10, "urgent_pct": 60,
       "guest_name": "Anna Secret"}


@pytest.fixture
def ready(monkeypatch):
    seen = []

    async def query(sql):
        seen.append(sql)
        return [ROW]

    monkeypatch.setattr(ai, "_ready", True)
    monkeypatch.setattr(ai, "_database", "arbio")
    monkeypatch.setattr(mcp_client.clickhouse_agent, "_session", object())
    monkeypatch.setattr(mcp_client, "clickhouse_agent_query", query)
    return seen


def test_only_numbers_come_back(ready):
    out = asyncio.run(ai.case_patterns("access_lockout"))
    assert out["cases"] == 10 and "Anna" not in json.dumps(out)


@pytest.mark.parametrize("bad", ["x' OR 1=1 --", "SELECT * FROM pack_reservations", "", None, ["access_lockout"], {}])
def test_free_text_never_reaches_the_database(ready, bad):
    assert not asyncio.run(ai.case_patterns(bad))["ok"]
    assert ready == []


def test_sql_is_constant(ready):
    asyncio.run(ai.case_patterns("access_lockout"))
    asyncio.run(ai.case_patterns("general_inquiry"))
    assert set(ready) == {"SELECT * FROM `arbio`.`agent_case_stats`"}


def test_text_in_a_number_column_is_refused(ready, monkeypatch):
    async def query(sql):
        return [{**ROW, "cases": "Anna Secret"}]

    monkeypatch.setattr(mcp_client, "clickhouse_agent_query", query)
    out = asyncio.run(ai.case_patterns("access_lockout"))
    assert not out["ok"] and "Anna" not in json.dumps(out)


def test_off_until_verified(ready, monkeypatch):
    monkeypatch.setattr(ai, "_ready", False)
    assert not asyncio.run(ai.case_patterns("access_lockout"))["ok"]
    assert ready == []


def test_grants_must_be_exactly_the_view():
    good = "GRANT SELECT ON arbio.agent_case_stats TO mia_agent"
    assert ai.grants_are_minimal([good], "arbio")
    assert not ai.grants_are_minimal([good, "GRANT SELECT ON arbio.mia_events TO mia_agent"], "arbio")
    assert not ai.grants_are_minimal(["GRANT SELECT ON arbio.* TO mia_agent"], "arbio")
    assert not ai.grants_are_minimal([good + " WITH GRANT OPTION"], "arbio")
    assert not ai.grants_are_minimal([], "arbio")


@pytest.mark.parametrize("error, denied", [
    ("Query execution failed: Not enough privileges", True), ("Unknown table", False), (None, False)])
def test_raw_data_must_be_refused(monkeypatch, error, denied):
    async def query(sql):
        if error:
            raise mcp_client.McpToolError(error)
        return [{"count()": 1}]

    monkeypatch.setattr(mcp_client, "clickhouse_agent_query", query)
    if denied:
        asyncio.run(ai.verify_denied("arbio"))
    else:
        with pytest.raises(RuntimeError):
            asyncio.run(ai.verify_denied("arbio"))


def test_no_connection_without_the_restricted_user(monkeypatch):
    monkeypatch.setattr(mcp_client, "agent_credentials", None)
    with pytest.raises(mcp_client.McpUnavailable):
        mcp_client._open_clickhouse_agent()


def test_view_exposes_no_identifying_column():
    columns = ai.VIEW_SELECT.split("FROM (")[0]
    for word in ("booking", "ticket", "payload", "call_id", "ts"):
        assert word not in columns


@pytest.mark.parametrize("name", ["arbio`; DROP USER x", "a.b", "", "x y"])
def test_names_that_are_not_plain_identifiers_are_refused(name):
    from app.analytics import quote_ident
    with pytest.raises(ValueError):
        quote_ident("arbio", name)


def test_provision_binds_the_password_hash_and_quotes_every_name():
    class Client:
        def __init__(self):
            self.sent = []

        def command(self, sql, parameters=None):
            self.sent.append((sql, parameters))

        def query(self, sql):
            return SimpleNamespace(result_rows=[(f"GRANT SELECT ON arbio.{ai.VIEW} TO {ai.AGENT_USER}",)])

    client = Client()
    store = SimpleNamespace(settings=SimpleNamespace(database="arbio"), _lock=threading.Lock(),
                            connect=lambda: client)
    env = ai.provision(store)
    create_user = next((sql, p) for sql, p in client.sent if sql.startswith("CREATE USER"))
    assert "%(digest)s" in create_user[0] and len(create_user[1]["digest"]) == 64
    assert env["CLICKHOUSE_PASSWORD"] not in json.dumps(client.sent)
    assert all("`arbio`.`" in sql for sql, _ in client.sent if sql.startswith(("CREATE OR REPLACE VIEW", "GRANT")))
