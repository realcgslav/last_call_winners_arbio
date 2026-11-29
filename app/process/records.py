"""Process state in one table (process_records): what a flow has started and where it stands.

Kinds: flat_hold, move_offer, stay_change, cleaning_change, key_out, parking_hold, emergency, repair_job, promise.
Each row has a booking, an optional case, a status, a due time and a JSON payload. Small, explicit helpers only.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from app.database import get_connection, utc_now_iso


class Records:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def _conn(self) -> sqlite3.Connection:
        return get_connection(self.db_path)

    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        d["data"] = json.loads(d.pop("data_json") or "{}")
        return d

    def add(self, kind: str, booking_code: str, *, status: str, data: dict[str, Any] | None = None,
            ticket_id: str | None = None, due_at: str | None = None) -> dict[str, Any]:
        now = utc_now_iso()
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO process_records (kind, booking_code, ticket_id, status, data_json, due_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, booking_code, ticket_id, status, json.dumps(data or {}, ensure_ascii=False, default=str), due_at,
                 now, now))
            conn.commit()
            return self.get(cur.lastrowid)

    def get(self, record_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            return self._row(conn.execute("SELECT * FROM process_records WHERE id = ?", (record_id,)).fetchone())

    def find(self, kind: str, booking_code: str | None = None, *, status: str | tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        q, args = "SELECT * FROM process_records WHERE kind = ?", [kind]
        if booking_code is not None:
            q += " AND booking_code = ?"
            args.append(booking_code)
        if status is not None:
            states = (status,) if isinstance(status, str) else status
            q += f" AND status IN ({','.join('?' * len(states))})"
            args += list(states)
        with self._conn() as conn:
            return [self._row(r) for r in conn.execute(q + " ORDER BY id", args)]

    def latest(self, kind: str, booking_code: str, status: str | tuple[str, ...] | None = None) -> dict[str, Any] | None:
        rows = self.find(kind, booking_code, status=status)
        return rows[-1] if rows else None

    def update(self, record_id: int, *, status: str | None = None, due_at: str | None = None,
               **data: Any) -> dict[str, Any] | None:
        cur = self.get(record_id)
        if not cur:
            return None
        merged = {**cur["data"], **data}
        with self._conn() as conn:
            conn.execute("UPDATE process_records SET status = ?, data_json = ?, due_at = COALESCE(?, due_at), updated_at = ? "
                         "WHERE id = ?", (status or cur["status"], json.dumps(merged, ensure_ascii=False, default=str),
                                          due_at, utc_now_iso(), record_id))
            conn.commit()
        return self.get(record_id)

    def clear(self, conn: sqlite3.Connection) -> None:
        conn.execute("DELETE FROM process_records")
