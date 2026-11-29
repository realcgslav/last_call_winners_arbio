"""Offline tests for the ClickHouse data-pack loader (no ClickHouse server needed)."""

import json
from pathlib import Path

import pytest

from app import arbio_data
from app.analytics import (
    DATA_DIR,
    ClickHouseSettings,
    build_tables,
    collections_from_file,
    event_row,
    flatten,
    infer_columns,
    load_data_pack,
)

FIXTURE_PACK = Path(__file__).resolve().parent / "fixtures" / "pack"   # synthetic, same schema as Arbio's pack


def test_flatten_nests_objects_and_keeps_lists():
    row = flatten({"a": 1, "guest": {"composition": {"adults": 2}}, "tags": ["x"], "empty": {}})
    assert row == {"a": 1, "guest_composition_adults": 2, "tags": ["x"], "empty": {}}


def test_object_lists_become_child_tables():
    tables = build_tables({"conversations": [{"id": "c1", "messages": [{"body": "hi"}, {"body": "yo"}]}]})
    kids = tables["pack_conversations__messages"]
    assert [k["_parent_id"] for k in kids] == ["c1", "c1"]
    assert [k["_position"] for k in kids] == [0, 1]


def test_infer_columns_types():
    cols = infer_columns([{"n": 1, "f": 2.5, "b": True, "s": "x", "mixed": 1},
                          {"n": None, "f": 3, "b": False, "s": None, "mixed": "y"}])
    assert cols == {"n": "Nullable(Float64)", "f": "Nullable(Float64)", "b": "Nullable(Bool)",
                    "s": "Nullable(String)", "mixed": "Nullable(String)"}


# The loader runs on the synthetic pack everywhere, and on Arbio's pack too when it is installed.
PACKS = [FIXTURE_PACK] + ([DATA_DIR] if arbio_data.available() else [])


@pytest.mark.parametrize("pack_dir", PACKS)
def test_smart_locks_split_into_devices_and_codes(pack_dir):
    colls = collections_from_file(pack_dir / "smart_locks.json")
    assert set(colls) == {"smart_locks_devices", "smart_locks_accesscodes"}


@pytest.mark.parametrize("pack_dir", PACKS)
def test_whole_data_pack_matches_meta_counts(pack_dir):
    tables = load_data_pack(data_dir=pack_dir)
    meta = json.loads((pack_dir / "_meta.json").read_text(encoding="utf-8"))["counts"]
    for file, count in meta.items():
        stem = file.removesuffix(".json")
        if isinstance(count, dict):
            for key, n in count.items():
                assert len(tables[f"pack_{stem}_{key.lower()}"]) == n
        else:
            assert len(tables[f"pack_{stem}"]) == count
    assert "pack_conversations__messages" in tables
    # data/ is not in git and its README is optional: every document that is there must be loaded.
    loaded = {d["name"] for d in tables["pack_documents"]}
    on_disk = {str(p.relative_to(pack_dir.parent)) for p in pack_dir.rglob("*")
               if p.is_file() and p.suffix.lower() in (".md", ".txt")}
    assert on_disk | {"HOW_WE_WORK.md", "SITUATIONS.md"} == loaded
    res = infer_columns(tables["pack_reservations"])
    assert res["totalPrice"] == "Nullable(Float64)" and res["guest_country"] == "Nullable(String)"


def test_event_row_for_decision():
    row = event_row({"type": "decision.evaluated", "timestamp": "2026-11-28T10:00:00+00:00",
                     "payload": {"call_id": "c", "recommended_path": "access", "recommended_priority": "P1_urgent",
                                 "should_escalate": True, "latency_ms": 420}})
    assert row[1:10] == ["decision.evaluated", "c", "", "", "P1_urgent", "access", "", 1, 420]


def test_disabled_without_host(monkeypatch):
    monkeypatch.setenv("CLICKHOUSE_HOST", "")
    assert not ClickHouseSettings.from_env().enabled


@pytest.mark.parametrize("host,secure,opt_out,enabled", [
    ("localhost", "0", "0", True), ("127.0.0.1", "0", "0", True), ("::1", "0", "0", True),
    ("ch.example.com", "1", "0", True), ("ch.example.com", "0", "0", False), ("10.0.0.5", "0", "0", False),
    ("ch.example.com", "0", "1", True),
])
def test_a_remote_clickhouse_needs_tls_unless_explicitly_allowed(monkeypatch, host, secure, opt_out, enabled):
    from app import mcp_client
    monkeypatch.setenv("CLICKHOUSE_HOST", host)
    monkeypatch.setenv("CLICKHOUSE_SECURE", secure)
    monkeypatch.setenv("CLICKHOUSE_ALLOW_PLAINTEXT", opt_out)
    monkeypatch.setenv("CLICKHOUSE_MCP", "1")
    s = ClickHouseSettings.from_env()
    assert s.enabled is enabled and s.plaintext_refused is not enabled
    assert mcp_client.clickhouse_configured() is enabled
