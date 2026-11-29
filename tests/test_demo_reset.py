"""'Clear all cases' starts the demo world again: cases, staff bookings and the hourly code-reset/unlock counters."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main, security

STAFF = {"Authorization": f"Bearer {security.STAFF_TOKEN}"}


def test_clearing_the_board_resets_the_flat_access_counters():
    key = "rsv-03585cf0370c:access"
    for _ in range(security.LIMITS["flat_access_actions_per_hour"]):
        assert security.FLAT_ACCESS.hit(key)
    assert not security.FLAT_ACCESS.hit(key)          # rehearsals used up the hour
    with TestClient(main.app, base_url="http://testserver") as c:
        assert c.delete("/api/tickets", headers=STAFF).status_code == 200
    assert security.FLAT_ACCESS.hit(key)              # the next take can open the door again
