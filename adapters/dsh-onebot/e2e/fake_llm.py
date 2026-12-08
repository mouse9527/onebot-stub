"""Deterministic OpenAI-compatible Chat Completions server for the e2e job (stands in for LiteLLM).

The current turn's input is every user message after the last assistant message. Replies:

- a ``[SCHEDULE REMINDER`` delivery → ``REMINDER-FIRED <reminder prompt>``;
- ``SCHEDULE-ME-<n>`` → a ``schedule_create`` tool call for a one-time reminder ``n`` seconds from
  now on this Session; after the tool result → ``SCHEDULED <n>s``;
- a judge prompt (un-@ group messages, ``没有 @ 你``) → speaks only when one of the new messages
  names ``大肥鱼``, otherwise ``[SILENT]``;
- ``[SILENT-ME]`` → ``[SILENT]``;
- ``LLM-DOWN`` in the latest bridge prompt → HTTP 503 every time (the model route is down: dsh's retries run out, so do
  the bridge's delayed retry, and she answers the fallback text);
- ``LLM-FLAKY`` in the latest bridge prompt → HTTP 503 until the bridge's delayed retry (its prompt carries ``这是重试``),
  which then succeeds;
- ``PERSONA-READ`` → a call of the ``get_my_persona`` MCP tool; after its result → ``PERSONA-RESULT <result>``;
- ``PERSONA-EDIT`` → a call of ``edit_my_persona`` when that tool is offered (``PERSONA-EDITED <result>``
  after it), otherwise ``NO-EDIT-TOOL`` (shadow mode must not offer it);
- anything else → ``好的，收到：<last line of the bridge prompt>``.

Every request is appended to a JSONL log (model, roles, tool names, which output-cap field was
used) so the job can assert on what dsh actually sent.

Usage: python fake_llm.py --port 4000 --log requests.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from aiohttp import web

MODEL = "poc-model"


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return ""


_SCHEDULE_ME = re.compile(r"SCHEDULE-ME-(\d+)")
_REMINDER_PROMPT = re.compile(r'reminder_prompt(?:_json)?"?\s*[:=]\s*"((?:[^"\\]|\\.)*)"')


def turn_inputs(messages: list[dict]) -> list[str]:
    """User texts of the current turn: everything after the last assistant message."""
    out: list[str] = []
    for m in messages:
        if m.get("role") == "assistant":
            out = []
        elif m.get("role") == "user":
            out.append(_text(m.get("content")))
    return out


def step_inputs(messages: list[dict]) -> list[str]:
    """User texts that started the current tool loop: after the last assistant message without tool calls.

    While she is calling tools the request ends with ``assistant(tool_calls) -> tool``, so
    :func:`turn_inputs` is empty there; this looks past those.
    """
    out: list[str] = []
    for m in messages:
        if m.get("role") == "assistant" and not m.get("tool_calls"):
            out = []
        elif m.get("role") == "user":
            out.append(_text(m.get("content")))
    return out


def bridge_prompt(inputs: list[str]) -> str:
    """The latest bridge prompt (``[QQ ...``) among ``inputs``; earlier ones may be left over from failed turns."""
    return next((t for t in reversed(inputs) if t.lstrip().startswith("[QQ ")), inputs[-1] if inputs else "")


def _judge(text: str) -> str:
    new = text.split("---")[0].splitlines()[1:]
    return "我在呢，叫我啦？" if any("大肥鱼" in line for line in new) else "[SILENT]"


def reply_for(messages: list[dict], tools: list[str] | None = None) -> str | dict:
    """Text to answer with, or a dict describing one tool call."""
    tools = tools or []
    if messages and messages[-1].get("role") == "tool":
        started = step_inputs(messages)
        if any("PERSONA-EDIT" in t for t in started):
            return "PERSONA-EDITED " + " ".join(_text(messages[-1].get("content")).split())[:400]
        if any("PERSONA-READ" in t for t in started):
            return "PERSONA-RESULT " + " ".join(_text(messages[-1].get("content")).split())[:400]
        users = [_text(m.get("content")) for m in messages if m.get("role") == "user"]
        seconds = next((m.group(1) for t in reversed(users) for m in [_SCHEDULE_ME.search(t)] if m), "?")
        return f"SCHEDULED {seconds}s"
    inputs = turn_inputs(messages)
    joined = "\n".join(inputs)
    if "[SCHEDULE REMINDER" in joined:
        found = _REMINDER_PROMPT.search(joined)
        return f"REMINDER-FIRED {found.group(1) if found else ''}".strip()
    if "PERSONA-EDIT" in joined:
        edit_tool = next((t for t in tools if t and t.endswith("edit_my_persona")), None)
        if not edit_tool:
            return "NO-EDIT-TOOL"
        return {"name": edit_tool, "arguments": {"new_persona": "影子模式里改的人设（不应发生）", "reason": "e2e shadow",
                                                 "base_version": "empty"}}
    persona_tool = next((t for t in tools if t and t.endswith("get_my_persona")), None)
    if "PERSONA-READ" in joined and persona_tool:
        return {"name": persona_tool, "arguments": {}}
    found = _SCHEDULE_ME.search(joined)
    tool = next((t for t in tools if t and t.endswith("schedule_create")), None)
    if found and tool:
        due = datetime.now(timezone.utc) + timedelta(seconds=int(found.group(1)))
        return {"name": tool, "arguments": {
            "title": "提醒喝水",
            "prompt": "到点了，提醒对方喝水（e2e）",
            "rrule": f"DTSTART:{due:%Y%m%dT%H%M%S}Z\nRRULE:FREQ=DAILY;COUNT=1",
            "target": "this_session",
        }}
    if "[SILENT-ME]" in joined:
        return "[SILENT]"
    prompt = bridge_prompt(inputs)
    if "没有 @ 你" in prompt:
        return _judge(prompt)
    lines = [ln.strip() for ln in prompt.strip().splitlines() if ln.strip() and not ln.strip().startswith("（")]
    last = lines[-1] if lines else ""
    return f"好的，收到：{last[:60]}"


def unavailable(messages: list[dict]) -> bool:
    """Whether this request fails with 503 (see LLM-DOWN / LLM-FLAKY above).

    Only the latest bridge prompt counts: a turn that failed leaves its prompt in the Session without an
    assistant answer, and it must not take down the later turns of that chat. The bridge's delayed retry
    is one prompt that repeats the message and adds the retry note.
    """
    prompt = bridge_prompt(step_inputs(messages))
    if "LLM-DOWN" in prompt:
        return True
    return "LLM-FLAKY" in prompt and "这是重试" not in prompt


def build_app(log_path: Path) -> web.Application:
    app = web.Application()

    async def models(_request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "fake"}]})

    async def chat(request: web.Request) -> web.StreamResponse:
        auth = request.headers.get("Authorization", "")
        body = await request.json()
        messages = body.get("messages") or []
        tools = [t.get("function", {}).get("name") for t in body.get("tools") or [] if isinstance(t, dict)]
        if unavailable(messages):
            entry = {"t": time.time(), "model": body.get("model"), "status": 503, "tools": tools,
                     "roles": [m.get("role") for m in messages], "has_bearer": auth.startswith("Bearer ") and len(auth) > 7,
                     "max_completion_tokens": body.get("max_completion_tokens"),
                     "user_texts": [_text(m.get("content")) for m in messages if m.get("role") == "user"],
                     "turn_inputs": turn_inputs(messages), "reply": None, "tool_call": None}
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            return web.json_response({"error": {"message": "fake upstream unavailable", "type": "service_unavailable",
                                                "code": 503}}, status=503)
        answer = reply_for(messages, tools)
        call = answer if isinstance(answer, dict) else None
        text = "" if call else answer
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
            "turn_inputs": turn_inputs(messages),
            "status": 200,
            "reply": text,
            "tool_call": call,
        }
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

        cid = f"chatcmpl-{uuid.uuid4().hex[:12]}"
        created = int(time.time())
        model = body.get("model") or MODEL
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        tool_calls = None
        if call:
            tool_calls = [{"index": 0, "id": f"call_{uuid.uuid4().hex[:12]}", "type": "function",
                           "function": {"name": call["name"], "arguments": json.dumps(call["arguments"], ensure_ascii=False)}}]
        finish = "tool_calls" if call else "stop"
        if not body.get("stream"):
            message = {"role": "assistant", "content": text or None}
            if tool_calls:
                message["tool_calls"] = [{k: v for k, v in tc.items() if k != "index"} for tc in tool_calls]
            return web.json_response({
                "id": cid, "object": "chat.completion", "created": created, "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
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
        if tool_calls:
            await emit({**base, "choices": [{"index": 0, "delta": {"tool_calls": tool_calls}, "finish_reason": None}]})
        await emit({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]})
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
