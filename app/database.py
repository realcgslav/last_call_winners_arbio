"""SQLite schema (bookings, cases, events, tasks, messages, staff schedule) and the built-in sample bookings."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS bookings (
    booking_code TEXT PRIMARY KEY,
    guest_name TEXT NOT NULL,
    guest_phone TEXT NOT NULL,
    guest_email TEXT NOT NULL,
    guest_tier TEXT NOT NULL,
    flat_name TEXT NOT NULL,
    flat_address TEXT NOT NULL,
    city TEXT NOT NULL,
    floor TEXT NOT NULL,
    check_in TEXT NOT NULL,
    check_out TEXT NOT NULL,
    total_eur INTEGER NOT NULL,
    smart_lock_model TEXT NOT NULL,
    smart_lock_id TEXT NOT NULL,
    smart_lock_pin TEXT NOT NULL,
    smart_lock_status TEXT NOT NULL,
    wifi_ssid TEXT NOT NULL,
    wifi_password TEXT NOT NULL,
    heating_system TEXT NOT NULL,
    cleaning_partner TEXT NOT NULL,
    notes TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    booking_code TEXT NOT NULL,
    guest_name TEXT NOT NULL,
    flat_name TEXT NOT NULL,
    category TEXT NOT NULL,
    resolution_path TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL,
    assigned_team TEXT NOT NULL,
    assigned_agent TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    credit_applied_eur INTEGER DEFAULT 0,
    escalated_to_human INTEGER DEFAULT 0,
    escalation_reason TEXT,
    handoff_summary TEXT,
    sla_minutes INTEGER DEFAULT 60,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (booking_code) REFERENCES bookings(booking_code)
);

CREATE TABLE IF NOT EXISTS ticket_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL,
    actor TEXT NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    metadata_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (ticket_id) REFERENCES tickets(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS guest_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_code TEXT NOT NULL,
    sim_at TEXT NOT NULL,
    direction TEXT NOT NULL,          -- in (from guest) | out (from Arbio)
    sender TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mia_conversations (
    call_id TEXT PRIMARY KEY,
    booking_code TEXT NOT NULL,
    guest_name TEXT,
    mode TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    ticket_id TEXT,
    escalated INTEGER DEFAULT 0,
    summary TEXT NOT NULL,
    transcript_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decision_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_id TEXT NOT NULL,
    booking_code TEXT,
    ticket_id TEXT,
    model TEXT NOT NULL,
    source TEXT NOT NULL,
    transcript_excerpt TEXT NOT NULL,
    recommended_path TEXT NOT NULL,
    recommended_priority TEXT NOT NULL,
    should_escalate INTEGER NOT NULL,
    escalation_triggers_json TEXT NOT NULL,
    answers_json TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

-- Shared staff schedule (app/scheduler.py): people from the data pack and the jobs Mia booked for them.
CREATE TABLE IF NOT EXISTS staff_resources (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,               -- cleaner | technician | field_ops
    partner TEXT,
    city TEXT,
    skills TEXT,
    availability TEXT,
    active INTEGER DEFAULT 1          -- 0 when ARBIO_RESOURCE_CAPACITY leaves this cleaner out
);

CREATE TABLE IF NOT EXISTS staff_bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_id TEXT NOT NULL,
    job TEXT NOT NULL,                -- express_cleaning | towel_change | housekeeping | linen_drop | repair
    title TEXT NOT NULL,
    skill TEXT,
    details TEXT DEFAULT '',
    booking_code TEXT NOT NULL,
    guest_name TEXT,
    flat_name TEXT,
    city TEXT,
    ticket_id TEXT,
    task_event_id INTEGER,
    start_at TEXT NOT NULL,           -- ISO with offset; the person is busy until end_at + travel buffer
    end_at TEXT NOT NULL,
    duration_min INTEGER NOT NULL,
    priority_score INTEGER NOT NULL,
    priority_label TEXT NOT NULL,
    case_priority TEXT,
    paid INTEGER NOT NULL DEFAULT 0,
    price_eur INTEGER DEFAULT 0,
    quantity INTEGER DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'booked',
    bumped_from TEXT,
    bumped_by INTEGER,
    bump_reason TEXT,
    bump_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_staff_bookings_resource ON staff_bookings (resource_id, start_at);

-- Process state of HOW_WE_WORK.md (app/process/records.py): flat and parking holds, pending stay changes, backup key
-- jobs, building emergencies, repair jobs, cleaning plan changes, Mia's promises. One row per thing, status + JSON.
CREATE TABLE IF NOT EXISTS process_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    booking_code TEXT NOT NULL,
    ticket_id TEXT,
    status TEXT NOT NULL,
    data_json TEXT NOT NULL DEFAULT '{}',
    due_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_process_records ON process_records (kind, booking_code, status);
"""

# Synthetic sample data (invented guests, flats, PINs and Wi-Fi passwords), used only when the data pack is absent.
# The Wi-Fi passwords look like credentials to secret scanners: they are not, hence the gitleaks:allow markers.
SEED_BOOKINGS: list[dict[str, Any]] = [
    {
        "booking_code": "ARB-2026-4812",
        "guest_name": "Lucas Meyer",
        "guest_phone": "+49 176 5550 1824",
        "guest_email": "lucas.meyer@example.de",
        "guest_tier": "VIP Repeat Guest (4th stay)",
        "flat_name": "Kreuzberg Loft 4B",
        "flat_address": "Oranienstraße 42, 10969 Berlin",
        "city": "Berlin",
        "floor": "4th Floor (Elevator)",
        "check_in": "2026-11-27 15:00",
        "check_out": "2026-12-02 11:00",
        "total_eur": 920,
        "smart_lock_model": "Nuki Smart Lock 4 Pro",
        "smart_lock_id": "NUKI-4B-991",
        "smart_lock_pin": "648219",
        "smart_lock_status": "online (battery 84%)",
        "wifi_ssid": "Arbio-Kreuzberg-4B",
        "wifi_password": "StayArbio2026!",  # gitleaks:allow (invented sample value)
        "heating_system": "Tado Smart Radiators (Central Gas Boiler)",
        "cleaning_partner": "BerlinShine Crew #3",
        "notes": "Requested quiet workspace for remote calls.",
    },
    {
        "booking_code": "ARB-2026-5190",
        "guest_name": "Hannah Kowalski",
        "guest_phone": "+49 151 5550 9311",
        "guest_email": "hannah.kowalski@example.com",
        "guest_tier": "Standard Guest",
        "flat_name": "Mitte Studio 2A",
        "flat_address": "Torstraße 118, 10119 Berlin",
        "city": "Berlin",
        "floor": "2nd Floor",
        "check_in": "2026-11-28 14:00",
        "check_out": "2026-12-01 11:00",
        "total_eur": 510,
        "smart_lock_model": "TTLock Keypad Pro",
        "smart_lock_id": "TTL-2A-410",
        "smart_lock_pin": "482910",
        "smart_lock_status": "online (battery 62%)",
        "wifi_ssid": "Arbio-Mitte-2A",
        "wifi_password": "TorStrasse2A!",  # gitleaks:allow (invented sample value)
        "heating_system": "District Heating + Smart Thermostat",
        "cleaning_partner": "BerlinShine Crew #1",
        "notes": "Late evening arrival confirmed.",
    },
    {
        "booking_code": "ARB-2026-6044",
        "guest_name": "David Lindner",
        "guest_phone": "+43 660 5550 4421",
        "guest_email": "david.lindner@corp-travel.at",
        "guest_tier": "Corporate Priority",
        "flat_name": "Neubau Terrace 6C",
        "flat_address": "Neubaugasse 27, 1070 Vienna",
        "city": "Vienna",
        "floor": "6th Floor (Penthouse)",
        "check_in": "2026-11-26 15:00",
        "check_out": "2026-12-03 11:00",
        "total_eur": 1480,
        "smart_lock_model": "Nuki Smart Lock 4 Pro",
        "smart_lock_id": "NUKI-6C-304",
        "smart_lock_pin": "903114",
        "smart_lock_status": "offline_warning (battery 9%)",
        "wifi_ssid": "Arbio-Neubau-6C",
        "wifi_password": "ViennaPenthouse6C",  # gitleaks:allow (invented sample value)
        "heating_system": "Underfloor Heating + Split AC",
        "cleaning_partner": "WienClean Team B",
        "notes": "Corporate travel account — priority SLA.",
    },
]


def get_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        # Seed bookings idempotently: real Arbio data pack when present, else the built-in samples
        from app import arbio_data

        use_pack = arbio_data.available()
        for b in (arbio_data.seed_bookings() if use_pack else [*SEED_BOOKINGS, arbio_data.UNVERIFIED_CALLER]):
            conn.execute(
                """
                INSERT OR IGNORE INTO bookings (
                    booking_code, guest_name, guest_phone, guest_email, guest_tier,
                    flat_name, flat_address, city, floor, check_in, check_out, total_eur,
                    smart_lock_model, smart_lock_id, smart_lock_pin, smart_lock_status,
                    wifi_ssid, wifi_password, heating_system, cleaning_partner, notes
                ) VALUES (
                    :booking_code, :guest_name, :guest_phone, :guest_email, :guest_tier,
                    :flat_name, :flat_address, :city, :floor, :check_in, :check_out, :total_eur,
                    :smart_lock_model, :smart_lock_id, :smart_lock_pin, :smart_lock_status,
                    :wifi_ssid, :wifi_password, :heating_system, :cleaning_partner, :notes
                )
                """,
                b,
            )

        # Seed initial sample tickets only if table is empty
        count = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        if count == 0 and not use_pack:
            now = utc_now_iso()
            seed_tickets = [
                (
                    "TKT-1041",
                    "ARB-2026-5190",
                    "Hannah Kowalski",
                    "Mitte Studio 2A",
                    "utilities_maintenance",
                    "utilities_maintenance",
                    "P3_normal",
                    "in_progress",
                    "Property Maintenance",
                    "Arbio AI Voice Agent",
                    "Coffee machine descaling alert",
                    "Guest reported espresso machine blinking red; replacement pods & quick descaling scheduled.",
                    0,
                    0,
                    None,
                    None,
                    120,
                    now,
                    now,
                ),
                (
                    "TKT-1042",
                    "ARB-2026-6044",
                    "David Lindner",
                    "Neubau Terrace 6C",
                    "access_lockout",
                    "access_lockout",
                    "P2_high",
                    "open",
                    "Access & Field Ops",
                    None,
                    "Low battery warning on Nuki smart lock (9%)",
                    "Telemetry alert: NUKI-6C-304 battery below 10%. Proactive battery swap queued before guest lockout.",
                    0,
                    0,
                    None,
                    None,
                    60,
                    now,
                    now,
                ),
            ]
            conn.executemany(
                """
                INSERT INTO tickets (
                    id, booking_code, guest_name, flat_name, category, resolution_path,
                    priority, status, assigned_team, assigned_agent, title, description,
                    credit_applied_eur, escalated_to_human, escalation_reason, handoff_summary,
                    sla_minutes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                seed_tickets,
            )
            conn.execute(
                """
                INSERT INTO ticket_events (ticket_id, actor, event_type, message, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    "TKT-1042",
                    "Arbio IoT Monitor",
                    "telemetry_alert",
                    "Battery dropped to 9% on NUKI-6C-304.",
                    json.dumps({"lock_id": "NUKI-6C-304", "battery_pct": 9}),
                    now,
                ),
            )
        conn.commit()
    finally:
        conn.close()
