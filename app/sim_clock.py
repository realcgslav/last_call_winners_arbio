"""Simulated time for replaying a situation day. Outside a replay it shows the data pack's snapshot time."""

from __future__ import annotations

import time
from datetime import datetime, timedelta

SNAPSHOT = datetime.fromisoformat("2026-11-28T10:00:00+01:00")


class SimClock:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.base = SNAPSHOT
        self.real_at_base = time.monotonic()
        self.speed = 60.0       # simulated seconds per real second
        self.running = False

    def now(self) -> datetime:
        if not self.running:
            return self.base
        return self.base + timedelta(seconds=(time.monotonic() - self.real_at_base) * self.speed)

    def _rebase(self) -> None:
        self.base, self.real_at_base = self.now(), time.monotonic()

    def start(self, speed: float | None = None) -> None:
        self._rebase()
        if speed:
            self.speed = speed
        self.running = True
        self.real_at_base = time.monotonic()

    def pause(self) -> None:
        self._rebase()
        self.running = False

    def jump_to(self, t: datetime) -> None:
        if t > self.now():
            self.base, self.real_at_base = t, time.monotonic()

    def label(self, t: datetime | None = None) -> str:
        return (t or self.now()).strftime("%a %d.%m. %H:%M")


clock = SimClock()
