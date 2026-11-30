"""Deterministic OpenAI-compatible Chat Completions server for the e2e job (stands in for LiteLLM).

Replies ``好的，收到：<last line of the last user message>``; a prompt containing
``[SILENT-ME]`` gets ``[SILENT]``. Every request is appended to a JSONL log (model, roles,
tool names, which output-cap field was used) so the job can assert on what dsh actually sent.

Usage: python fake_llm.py --port 4000 --log requests.jsonl
"""

from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path

from aiohttp import web

MODEL = "poc-model"


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


def reply_for(messages: list[dict]) -> str:
    user = [m for m in messages if m.get("role") == "user"]
    text = _text(user[-1].get("content")) if user else ""
    if "[SILENT-ME]" in text:
        return "[SILENT]"
    lines = [ln.strip() for ln in text.strip().splitlines() if ln.strip() and not ln.strip().startswith("（")]
    last = lines[-1] if lines else ""
    return f"好的，收到：{last[:60]}"


def build_app(log_path: Path) -> web.Application:
    app = web.Application()

    async def models(_request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "fake"}]})

    async def chat(request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        body = await request.json()
        messages = body.get("messages") or []
        tools = [t.get("function", {}).get("name") for t in body.get("tools") or [] if isinstance(t, dict)]
        text = reply_for(messages)
        entry = {
            "t": time.time(),
            "model": body.get("model"),
            "stream": bool(body.get("stream")),
            "roles": [m.get("role") for m in messages],
            "tools": tools,
            "max_tokens": body.get("max_tokens"),
            "max_completion_tokens": body.get("max_completion_tokens"),
            "has_bearer": auth.startswith("Bearer ") and len(auth) > 7,
            "last_user": _text(next((m.get("content") for m in reversed(messages) if m.get("role") == "user"), "")),
            "user_texts": [_text(m.get("content")) for m in messages if m.get("role") == "user"],
            "reply": text,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time.time())
        model = body.get("model") or MODEL
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        if not body.get("stream"):
            return web.json_response({
                "id": cid, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": usage,
            })
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await resp.prepare(request)

        async def emit(obj) -> None:
            await resp.write(f"data: {json.dumps(obj, ensure_ascii=False)}\n\n".encode())

        base = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model}
        await emit({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]})
        for i in range(0, len(text), 8):
            await emit({**base, "choices": [{"index": 0, "delta": {"content": text[i : i + 8]}, "finish_reason": None}]})
        await emit({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
        await emit({**base, "choices": [], "usage": usage})
        await resp.write(b"data: [DONE]\n\n")
        await resp.write_eof()
        return resp

    for prefix in ("", "/v1"):
        app.router.add_get(f"{prefix}/models", models)
        app.router.add_post(f"{prefix}/chat/completions", chat)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4000)
    parser.add_argument("--log", default="llm-requests.jsonl")
    args = parser.parse_args()
    web.run_app(build_app(Path(args.log)), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
