"""Shadow mode (``BRIDGE_SHADOW=1``): read only, record what she would have done.

Every turn still runs against dsh, but nothing is sent to the chat. One JSON line per decision goes to
``BRIDGE_SHADOW_LOG`` (default ``$DSH_HOME/bridge/shadow.jsonl``) for people to grade by hand:

``{"t": <unix>, "time": "<local ISO time>", "chat": "qq-group-30003", "kind": "mention|poke|private|judge|unsolicited",
"decision": "speak|silent|error|fallback", "draft": "<her reply, or the fallback text>", "quote": "<message id or null>",
"input": "<the prompt she saw>", "finish": "<finish reason>", "attempt": 1}``

``input`` is the prompt the bridge built (sender names and message text as the chat showed them), so the
file holds chat content: keep it on the runtime's private volume and strip it before sharing.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("dsh_onebot.shadow")


class ShadowLog:
    def __init__(self, path: str) -> None:
        self.path = Path(path) if path else None
        self.records: list[dict] = []  # for tests / diagnostics (last few only)
        self._lock = threading.Lock()

    def write(self, **record: object) -> dict:
        now = time.time()
        entry = {"t": round(now, 3), "time": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"), **record}
        self.records.append(entry)
        del self.records[:-200]
        if self.path is None:
            return entry
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as f:
                    f.write(line)
        except OSError:
            log.exception("shadow record could not be written to %s", self.path)
        return entry
