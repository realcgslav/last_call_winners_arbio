"""The conversations live right now (read by the dashboard, /tech and the staff endpoints)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

log = logging.getLogger("arbio.live")


if TYPE_CHECKING:
    from app.live_agent import CallSession

LIVE_CALLS: dict[str, CallSession] = {}   # booking_code -> the conversation currently live (the newest one)
ACTIVE_CALLS: list[CallSession] = []        # every live conversation, to re-point LIVE_CALLS when one of two ends
