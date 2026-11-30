"""MCP server exposing the persona store as three tools."""

from __future__ import annotations

import hmac
from typing import Any

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from .store import PersonaError, PersonaStore

INSTRUCTIONS = (
    "这是你修改自己人设的唯一途径。先用 get_my_persona 读当前人设和 version，"
    "再用 edit_my_persona 提交整份新人设、改动原因和读到的 version（base_version）。"
    "每次修改都会留下 git 提交、快照和 changelog。"
)


def build_server(
    store: PersonaStore,
    *,
    name: str = "edit-my-persona",
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
) -> FastMCP:
    security = None
    if host not in ("127.0.0.1", "localhost", "::1"):
        # Inside the cluster the server is reached through a Service name; Bearer auth is the gate.
        security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    mcp = FastMCP(
        name,
        instructions=INSTRUCTIONS,
        host=host,
        port=port,
        streamable_http_path=path,
        transport_security=security,
    )

    async def _call(fn: Any, *args: Any) -> dict[str, Any]:
        try:
            return await anyio.to_thread.run_sync(fn, *args)
        except PersonaError as exc:
            return exc.to_dict()

    @mcp.tool()
    async def get_my_persona() -> dict[str, Any]:
        """读取你当前的人设全文。返回 content、version（修改时作为 base_version 传回）和最近一次提交 commit。"""
        return await _call(store.get)

    @mcp.tool()
    async def edit_my_persona(new_persona: str, reason: str, base_version: str) -> dict[str, Any]:
        """整份替换你的人设。

        new_persona: 新人设全文（不是差异，是完整内容）。
        reason: 为什么改，一两句话，会写进 changelog 和提交说明。
        base_version: 你上次用 get_my_persona 读到的 version；人设在此之后被改过则拒绝（error=version_conflict），
        需要重新读取后再改。
        """
        return await _call(store.edit, new_persona, reason, base_version)

    @mcp.tool()
    async def get_persona_history(limit: int = 10) -> dict[str, Any]:
        """列出最近的人设修改记录（提交、时间、说明），最多 100 条。"""
        return await _call(store.history, limit)

    return mcp


class BearerAuth:
    """ASGI middleware: serves ``/healthz`` and, when a token is set, requires
    ``Authorization: Bearer <token>`` on every other HTTP request."""

    def __init__(self, app: Any, token: str | None) -> None:
        if token is not None and not token:
            raise ValueError("token must not be empty")
        self.app = app
        self._expected = f"Bearer {token}".encode() if token is not None else None

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") == "/healthz":
            await _plain(send, 200, b"ok")
            return
        if self._expected is None:
            await self.app(scope, receive, send)
            return
        supplied = b""
        for key, value in scope.get("headers", []):
            if key == b"authorization":
                supplied = value
                break
        if not hmac.compare_digest(supplied, self._expected):
            await _plain(send, 401, b"unauthorized", extra=[(b"www-authenticate", b"Bearer")])
            return
        await self.app(scope, receive, send)


async def _plain(send: Any, status: int, body: bytes, extra: list | None = None) -> None:
    headers = [(b"content-type", b"text/plain; charset=utf-8"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + (extra or [])})
    await send({"type": "http.response.body", "body": body})


def build_http_app(mcp: FastMCP, token: str | None) -> Any:
    return BearerAuth(mcp.streamable_http_app(), token)
