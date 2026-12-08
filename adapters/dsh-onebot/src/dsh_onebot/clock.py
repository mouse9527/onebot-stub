"""A read-only ``now`` tool for her, served as a tiny MCP server on loopback (M-663).

dsh tells the model the time only through its ``time-context`` row, which skips a reading while the
Session's previous one is younger than 10 minutes. In a busy chat most turns therefore do not know the
time, and "remind me in two minutes" cannot be scheduled. dsh 0.2.3-alpha.3 has no tool that returns
the current time, and the SDK cannot register client-side tools, so the bridge serves one itself:

- an MCP server (Streamable HTTP, JSON responses only, no SSE stream, no sessions) on
  ``BRIDGE_CLOCK_LISTEN`` (default ``127.0.0.1:6701``) at ``/mcp``;
- one tool, ``now`` (in dsh: ``mcp__clock__now``), without arguments: the current time in
  ``BRIDGE_CLOCK_TIME_ZONE`` (default Asia/Shanghai) with date and weekday;
- server ``instructions`` (dsh adds them to the system prompt): call it whenever she needs to know the time.

The tool only reads the clock, so it is loaded in shadow mode too (it is part of the generated patch,
not of ``DSH_PATCHES``).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from aiohttp import web

log = logging.getLogger("dsh_onebot.clock")

#: MCP server name in the generated patch row; dsh names the tool ``mcp__<server>__now``.
SERVER_NAME = "clock"
TOOL_NAME = "now"
PATH = "/mcp"

#: Used when the client asks for no (or a malformed) protocol version.
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")


def _offset(moment: datetime) -> str:
    text = moment.strftime("%z")  # +0800
    return f"{text[:3]}:{text[3:]}" if text else "+00:00"


def now_payload(time_zone: str, now: datetime | None = None) -> dict[str, Any]:
    """The current time in ``time_zone`` (``now`` is for tests; it is converted to that zone)."""
    zone = ZoneInfo(time_zone)
    moment = (now or datetime.now(zone)).astimezone(zone).replace(microsecond=0)
    return {
        "now": moment.isoformat(),
        "date": moment.strftime("%Y-%m-%d"),
        "time": moment.strftime("%H:%M:%S"),
        "weekday": _WEEKDAYS[moment.weekday()],
        "time_zone": time_zone,
        "utc_offset": _offset(moment),
        "unix": int(moment.timestamp()),
    }


def now_text(payload: dict[str, Any]) -> str:
    """Tool result text: one readable line, then the same facts as JSON."""
    line = (f"现在是 {payload['date']}（{payload['weekday']}）{payload['time']}，"
            f"{payload['time_zone']}（UTC{payload['utc_offset']}）。")
    return line + "\n" + json.dumps(payload, ensure_ascii=False)


def instructions(time_zone: str) -> str:
    return (
        f"工具 mcp__{SERVER_NAME}__{TOOL_NAME} 返回现在的时间（{time_zone}，带日期和星期）。"
        "需要知道现在几点时先调用它：比如有人说「X 分钟后提醒我」「几点提醒我」，或者问今天几号、星期几。"
        "按它返回的时间来算，不要猜，也不要让对方告诉你现在几点。"
    )


def tool_definition(time_zone: str) -> dict[str, Any]:
    return {
        "name": TOOL_NAME,
        "description": (f"返回现在的时间（{time_zone}）：日期、时分秒、星期、UTC 偏移。"
                        "要知道现在几点、今天几号或星期几时调用，例如算「X 分钟后」的到点时间。只读，没有参数。"),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "idempotentHint": False, "openWorldHint": False},
    }


class ClockServer:
    """JSON-RPC over Streamable HTTP, just enough of MCP for ``tools/list`` and ``tools/call``."""

    def __init__(self, time_zone: str, *, version: str = "0", on_call: Callable[[], None] | None = None) -> None:
        ZoneInfo(time_zone)  # fail at startup, not on the first call
        self.time_zone = time_zone
        self.version = version
        self.on_call = on_call
        self.calls = 0

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_post(PATH, self.handle_post)
        app.router.add_get(PATH, self.handle_other)
        app.router.add_delete(PATH, self.handle_other)
        return app

    async def handle_other(self, request: web.Request) -> web.Response:
        # No server-to-client SSE stream and no sessions to delete: 405 tells the client so.
        return web.Response(status=405, headers={"Allow": "POST"})

    async def handle_post(self, request: web.Request) -> web.Response:
        try:
            body = await request.json(loads=json.loads)
        except (ValueError, UnicodeDecodeError):
            return web.json_response(_error(None, -32700, "parse error"), status=400)
        if isinstance(body, list):
            replies = [r for r in (self.dispatch(m) for m in body) if r is not None]
            return web.json_response(replies) if replies else web.Response(status=202)
        reply = self.dispatch(body)
        return web.Response(status=202) if reply is None else web.json_response(reply)

    def dispatch(self, message: Any) -> dict | None:
        """Answer one JSON-RPC message; ``None`` for notifications and client responses."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "invalid request")
        method = message.get("method")
        if "id" not in message:
            return None  # a notification (notifications/initialized, cancelled, ...) or a response
        ident = message["id"]
        params = message.get("params") or {}
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = requested if isinstance(requested, str) and requested else DEFAULT_PROTOCOL_VERSION
            return _result(ident, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "dsh-onebot-clock", "version": self.version},
                "instructions": instructions(self.time_zone),
            })
        if method == "ping":
            return _result(ident, {})
        if method == "tools/list":
            return _result(ident, {"tools": [tool_definition(self.time_zone)]})
        if method == "tools/call":
            name = params.get("name") if isinstance(params, dict) else None
            if name != TOOL_NAME:
                return _error(ident, -32602, f"unknown tool: {name}")
            payload = now_payload(self.time_zone)
            self.calls += 1
            if self.on_call is not None:
                self.on_call()
            log.info("clock: now() -> %s", payload["now"])
            return _result(ident, {"content": [{"type": "text", "text": now_text(payload)}], "isError": False})
        return _error(ident, -32601, f"method not found: {method}")


def _result(ident: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def _error(ident: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}
