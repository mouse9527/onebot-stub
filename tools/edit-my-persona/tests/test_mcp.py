"""Call the tools through a real MCP client: in-memory, over stdio and over streamable HTTP."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from conftest import SEED, commit_count
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.shared.memory import create_connected_server_and_client_session

from edit_my_persona.server import build_server
from edit_my_persona.store import CHANGELOG

NEW = "# 大肥鱼\n\n你是大肥鱼，偶尔毒舌。\n"
TOOLS = {"get_my_persona", "edit_my_persona", "get_persona_history"}


def payload(result) -> dict:
    assert not result.isError, result
    return json.loads(result.content[0].text)


async def exercise(client: ClientSession, repo: Path) -> None:
    names = {t.name for t in (await client.list_tools()).tools}
    assert names == TOOLS

    got = payload(await client.call_tool("get_my_persona", {}))
    assert got["content"] == SEED

    res = payload(
        await client.call_tool(
            "edit_my_persona", {"new_persona": NEW, "reason": "MCP 调用测试", "base_version": got["version"]}
        )
    )
    assert res["ok"] and res["changed"]
    assert (repo / "SOUL.md").read_text(encoding="utf-8") == NEW
    assert "MCP 调用测试" in (repo / CHANGELOG).read_text(encoding="utf-8")

    stale = payload(
        await client.call_tool(
            "edit_my_persona", {"new_persona": NEW + "x\n", "reason": "旧版本", "base_version": got["version"]}
        )
    )
    assert stale == {
        "ok": False,
        "error": "version_conflict",
        "message": stale["message"],
        "current_version": res["version"],
        "current_commit": res["commit"],
    }

    hist = payload(await client.call_tool("get_persona_history", {"limit": 5}))
    assert hist["entries"][0]["subject"] == "persona: MCP 调用测试"


async def test_in_memory_client(store, repo: Path) -> None:
    async with create_connected_server_and_client_session(build_server(store)) as client:
        await exercise(client, repo)


async def test_in_memory_concurrent_edits_only_one_wins(store, repo: Path) -> None:
    async with create_connected_server_and_client_session(build_server(store)) as client:
        base = payload(await client.call_tool("get_my_persona", {}))["version"]
        results = await asyncio.gather(
            *[
                client.call_tool("edit_my_persona", {"new_persona": f"{NEW}{i}\n", "reason": f"并发 {i}", "base_version": base})
                for i in range(2)
            ]
        )
    outcomes = sorted(payload(r)["ok"] for r in results)
    assert outcomes == [False, True]
    assert commit_count(repo) == 2


async def test_validation_errors_are_reported_to_the_agent(store) -> None:
    async with create_connected_server_and_client_session(build_server(store)) as client:
        res = payload(await client.call_tool("edit_my_persona", {"new_persona": "  ", "reason": "r", "base_version": "x"}))
    assert res["ok"] is False and res["error"] == "empty_persona"


async def test_stdio_subprocess(repo: Path) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "edit_my_persona", "--transport", "stdio", "--repo-dir", str(repo)],
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
        await client.initialize()
        await exercise(client, repo)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def http_server(repo: Path):
    port = _free_port()
    env = {**os.environ, "PERSONA_MCP_TOKEN": "s3cret-token"}
    proc = subprocess.Popen(
        [sys.executable, "-m", "edit_my_persona", "--transport", "http", "--host", "127.0.0.1",
         "--port", str(port), "--repo-dir", str(repo)],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )  # fmt: skip
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 20
    while True:
        try:
            if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        if proc.poll() is not None or time.monotonic() > deadline:
            proc.kill()
            out = proc.stdout.read() if proc.stdout else ""
            raise AssertionError(f"server did not come up:\n{out}")
        time.sleep(0.2)
    yield base
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


async def test_streamable_http_with_bearer_token(http_server: str, repo: Path) -> None:
    headers = {"Authorization": "Bearer s3cret-token"}
    async with streamablehttp_client(f"{http_server}/mcp", headers=headers) as (read, write, _), ClientSession(
        read, write
    ) as client:
        await client.initialize()
        await exercise(client, repo)


def test_http_rejects_missing_or_wrong_token(http_server: str) -> None:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
    }
    accept = {"Accept": "application/json, text/event-stream"}
    assert httpx.post(f"{http_server}/mcp", json=init, headers=accept).status_code == 401
    wrong = {**accept, "Authorization": "Bearer nope"}
    r = httpx.post(f"{http_server}/mcp", json=init, headers=wrong)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
