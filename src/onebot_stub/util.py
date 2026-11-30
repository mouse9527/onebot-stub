"""Small helpers: duration parsing and the scenario clock."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

_DURATION_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
_UNIT = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, None: 1.0}


def parse_duration(value: Any, *, field: str = "duration") -> float:
    """Parse ``5``, ``2.5``, ``"500ms"``, ``"20s"``, ``"2m"``, ``"1h"`` into seconds."""
    if isinstance(value, bool):
        raise ValueError(f"{field}: expected a duration, got {value!r}")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        m = _DURATION_RE.match(value)
        if not m:
            raise ValueError(f"{field}: cannot parse duration {value!r}")
        seconds = float(m.group(1)) * _UNIT[m.group(2)]
    else:
        raise ValueError(f"{field}: expected a duration, got {value!r}")
    if seconds < 0:
        raise ValueError(f"{field}: duration must be >= 0, got {value!r}")
    return seconds


class Clock:
    """Real-time clock with a timeline scale.

    ``t`` is real seconds since :meth:`start`. Scenario ("timeline") durations are
    multiplied by ``scale`` before sleeping, so tests can replay a 60 s scenario in
    0.6 s with ``scale=0.01``. Anything that waits on the runtime under test
    (reply timeouts, linger, attribution windows) is real time and never scaled.
    """

    def __init__(self, scale: float = 1.0) -> None:
        if scale <= 0:
            raise ValueError("time scale must be > 0")
        self.scale = scale
        self._t0 = time.monotonic()
        self._wall0 = time.time()

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._wall0 = time.time()

    def now(self) -> float:
        """Real seconds since start."""
        return time.monotonic() - self._t0

    def wall(self) -> float:
        """Unix time corresponding to now (monotonic-anchored)."""
        return self._wall0 + self.now()

    def timeline(self, seconds: float) -> float:
        """Convert timeline seconds to real seconds."""
        return seconds * self.scale

    async def sleep(self, timeline_seconds: float) -> None:
        if timeline_seconds > 0:
            await asyncio.sleep(timeline_seconds * self.scale)

    async def sleep_until(self, real_t: float) -> None:
        delay = real_t - self.now()
        if delay > 0:
            await asyncio.sleep(delay)
