"""JSONL recorder: one line per injected event, received action, connection change.

Every record carries the ``run`` id of the process that wrote it. Recordings are opened
in append mode (a restarted pod keeps its history), so one file may hold several runs;
the report keeps them apart by this id.
"""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

MAX_FRAME_BYTES = 64 * 1024


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def clip_frame(frame: Any) -> Any:
    """Keep recordings small: replace frames larger than 64 KiB by a summary."""
    try:
        size = len(json.dumps(frame, ensure_ascii=False))
    except (TypeError, ValueError):
        return repr(frame)[:1024]
    if size <= MAX_FRAME_BYTES:
        return frame
    summary = {"_clipped_bytes": size}
    if isinstance(frame, dict):
        for key in ("post_type", "message_type", "notice_type", "action", "message_id"):
            if key in frame:
                summary[key] = frame[key]
    return summary


def new_run_id() -> str:
    """Unique id for one ``run`` invocation, e.g. ``20261130T041500Z-1a2b3c``."""
    return datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


class Recorder:
    """Appends records to a JSONL file (if a path is given) and keeps them in memory."""

    def __init__(self, path: str | Path | None, *, target: str, wall: Any, run: str | None = None) -> None:
        self.target = target
        self.run = run or new_run_id()
        self.records: list[dict] = []
        self._wall = wall
        self._fh: IO[str] | None = None
        if path is not None:
            p = Path(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            self._fh = p.open("a", encoding="utf-8")

    def write(self, rtype: str, t: float, **fields: Any) -> dict:
        record = {
            "type": rtype, "target": self.target, "run": self.run, "t": round(t, 4), "wall": _iso(self._wall()),
        }
        record.update(fields)
        self.records.append(record)
        if self._fh is not None:
            self._fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            self._fh.flush()
        return record

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def read_records(path: str | Path) -> list[dict]:
    out = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out
