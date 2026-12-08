"""The read-only clock tool (M-663): payload, and the MCP endpoint dsh's MCP client talks to."""

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfoNotFoundError

import pytest
from aiohttp.test_utils import TestClient, TestServer

from dsh_onebot.clock import ClockServer, instructions, now_payload, now_text


def test_now_payload_in_shanghai():
    p = now_payload("Asia/Shanghai", datetime(2026, 12, 8, 10, 0, 5, 123456, tzinfo=timezone.utc))
    assert p == {
        "now": "2026-12-08T18:00:05+08:00",
        "date": "2026-12-08",
        "time": "18:00:05",
        "weekday": "星期二",
        "time_zone": "Asia/Shanghai",
        "utc_offset": "+08:00",
        "unix": 1796724005,
    }
    text = now_text(p)
    assert text.splitlines()[0] == "现在是 2026-12-08（星期二）18:00:05，Asia/Shanghai（UTC+08:00）。"
    assert json.loads(text.splitlines()[1]) == p


def test_now_payload_other_zone():
    p = now_payload("UTC", datetime(2026, 12, 6, 23, 59, 59, tzinfo=timezone.utc))
    assert (p["now"], p["weekday"], p["utc_offset"]) == ("2026-12-06T23:59:59+00:00", "星期日", "+00:00")


def test_unknown_zone_fails_at_startup():
    with pytest.raises(ZoneInfoNotFoundError):
        ClockServer("Mars/Olympus")


@pytest.fixture
async def mcp():
    calls = []
    server = ClockServer("Asia/Shanghai", version="9.9", on_call=lambda: calls.append(1))
    client = TestClient(TestServer(server.app()))
    await client.start_server()
    client.calls = calls
    yield client
    await client.close()


async def rpc(client, message, status=200):
    resp = await client.post("/mcp", json=message,
                             headers={"Accept": "application/json, text/event-stream"})
    assert resp.status == status
    return await resp.json() if status == 200 else None


async def test_initialize_echoes_the_protocol_version_and_carries_instructions(mcp):
    reply = await rpc(mcp, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    result = reply["result"]
    assert reply["id"] == 1
    assert result["protocolVersion"] == "2025-03-26"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"] == {"name": "dsh-onebot-clock", "version": "9.9"}
    assert result["instructions"] == instructions("Asia/Shanghai")
    assert "mcp__clock__now" in result["instructions"] and "先调用它" in result["instructions"]
    # notifications get 202 without a body
    await rpc(mcp, {"jsonrpc": "2.0", "method": "notifications/initialized"}, status=202)


async def test_tools_list_and_call(mcp):
    tools = (await rpc(mcp, {"jsonrpc": "2.0", "id": "a", "method": "tools/list"}))["result"]["tools"]
    assert [t["name"] for t in tools] == ["now"]
    assert tools[0]["inputSchema"]["type"] == "object" and tools[0]["annotations"]["readOnlyHint"] is True
    reply = await rpc(mcp, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "now", "arguments": {}}})
    result = reply["result"]
    assert result["isError"] is False
    payload = json.loads(result["content"][0]["text"].splitlines()[1])
    assert payload["time_zone"] == "Asia/Shanghai" and payload["now"].endswith("+08:00")
    assert abs(payload["unix"] - datetime.now(timezone.utc).timestamp()) < 5
    assert mcp.calls == [1]


async def test_errors_and_other_methods(mcp):
    reply = await rpc(mcp, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "bash"}})
    assert reply["error"]["code"] == -32602
    reply = await rpc(mcp, {"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert reply["error"]["code"] == -32601
    assert (await rpc(mcp, {"jsonrpc": "2.0", "id": 5, "method": "ping"}))["result"] == {}
    batch = await rpc(mcp, [{"jsonrpc": "2.0", "id": 6, "method": "ping"},
                            {"jsonrpc": "2.0", "method": "notifications/cancelled"}])
    assert batch == [{"jsonrpc": "2.0", "id": 6, "result": {}}]
    resp = await mcp.post("/mcp", data=b"{not json", headers={"Content-Type": "application/json"})
    assert resp.status == 400 and (await resp.json())["error"]["code"] == -32700
    # no SSE stream, no sessions
    assert (await mcp.get("/mcp")).status == 405
    assert (await mcp.delete("/mcp")).status == 405
    assert mcp.calls == []
