from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from ...core.media import load_image_ref
from ...core.models import resolve_model
from ...core.prompt import FlatPrompt, flatten_messages, message_turns
from ...core.tools import extract_tool_calls
from ...drivers.base import ChatRequest, InputImage
from ...errors import InvalidRequest, Muse2APIError
from ...services.container import Services
from ..deps import conversation_key, get_services, require_api_key
from ..schemas import ChatCompletionRequest

log = logging.getLogger(__name__)
router = APIRouter(tags=["chat"], dependencies=[Depends(require_api_key)])


def _approx_tokens(text_or_chars: str | int) -> int:
    n = text_or_chars if isinstance(text_or_chars, int) else len(text_or_chars)
    return max(1, n // 4)


def _sse(payload: dict[str, Any] | str) -> bytes:
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return f"data: {data}\n\n".encode()


def _effective_tools(body: ChatCompletionRequest) -> list[dict[str, Any]] | None:
    """Honor ``tool_choice="none"`` by suppressing tool schemas and extraction."""
    if not body.tools or body.tool_choice == "none":
        return None
    return body.tools


async def _build_chat_request(request: Request, body: ChatCompletionRequest,
                              svc: Services, flat: FlatPrompt,
                              tools: list[dict[str, Any]] | None,
                              ) -> tuple[ChatRequest, asyncio.Event]:
    """Assemble the upstream ChatRequest from the flattened message payload."""
    images = [InputImage(*(await load_image_ref(ref))) for ref in flat.images]
    images.extend(
        InputImage(data=att.text.encode("utf-8"), mime="text/plain", filename=att.filename)
        for att in flat.attachments
    )
    cancel = asyncio.Event()
    req = ChatRequest(
        prompt=flat.text,
        model=resolve_model(body.model, "chat").id,
        images=images,
        timeout=svc.settings.chat_timeout,
        first_token_timeout=svc.settings.first_token_timeout,
        # Requests with tools or overflow attachments are never continued on an
        # existing thread: a follow-up sends only the new user text, which would
        # drop agent-step framing, tool outputs, or attached history context.
        conversation_hint=None if (tools or flat.attachments) else conversation_key(request, body.user),
        turns=message_turns([m.model_dump() for m in body.messages]),
        cancel=cancel,
    )
    return req, cancel


def _completion_payload(ids: _CompletionIds, text: str,
                        prompt_text: str | int) -> dict[str, Any]:
    """Assemble the non-streaming chat completion response."""
    return {
        "id": ids.completion_id,
        "object": "chat.completion",
        "created": ids.created,
        "model": ids.model_name,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": _usage(prompt_text, text),
    }


def _usage(prompt_text: str | int, completion_text: str) -> dict[str, Any]:
    pt = _approx_tokens(prompt_text)
    ct = _approx_tokens(completion_text)
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}


def _tool_calls_payload(ids: _CompletionIds, text: str,
                        tool_calls: list[dict[str, Any]],
                        prompt_text: str | int) -> dict[str, Any]:
    """Assemble a non-streaming completion that ends in tool calls."""
    return {
        "id": ids.completion_id,
        "object": "chat.completion",
        "created": ids.created,
        "model": ids.model_name,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": text,
                "tool_calls": tool_calls,
            },
            "finish_reason": "tool_calls",
        }],
        "usage": _usage(prompt_text, text),
    }


def _tool_deltas(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Render tool calls as streaming delta fragments."""
    out: list[dict[str, Any]] = []
    for i, tc in enumerate(tool_calls):
        out.append({
            "index": i,
            "id": tc["id"],
            "type": "function",
            "function": {
                "name": tc["function"]["name"],
                "arguments": tc["function"]["arguments"],
            },
        })
    return out


def _tool_calls_chunk(completion_id: str, created: int, model_name: str,
                      remaining: str, tool_calls: list[dict[str, Any]]) -> bytes:
    return _sse({
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [{
            "index": 0,
            "delta": {
                "role": "assistant",
                "content": remaining,
                "tool_calls": _tool_deltas(tool_calls),
            },
            "finish_reason": None,
        }],
    })


def _tool_calls_finish(completion_id: str, created: int, model_name: str) -> bytes:
    return _sse({
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
    })


def _usage_chunk(completion_id: str, created: int, model_name: str,
                 prompt_text: str | int, completion_text: str) -> bytes:
    return _sse({
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model_name,
        "choices": [],
        "usage": _usage(prompt_text, completion_text),
    })


async def _collect_first(stream: AsyncIterator[str], svc: Services) -> tuple[str, list[bytes]]:
    """Pre-fetch the first delta; emit SSE heartbeats while waiting (C4)."""
    interval = float(svc.settings.stream_heartbeat_interval)
    if interval <= 0:
        try:
            return await anext(stream), []
        except StopAsyncIteration:
            return "", []
    pending = asyncio.ensure_future(anext(stream))
    heartbeats: list[bytes] = []
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if done:
                try:
                    return pending.result(), heartbeats
                except StopAsyncIteration:
                    return "", heartbeats
            heartbeats.append(b": keepalive\n\n")
    finally:
        if not pending.done():
            pending.cancel()


def _available_tool_names(tools: list[dict[str, Any]] | None) -> list[str]:
    return [t.get("function", t).get("name") for t in (tools or [])]


def _message_has_tool_run(m: Any) -> bool:
    """A message that either returned a tool result or requested tool calls."""
    return m.role == "tool" or bool(getattr(m, "tool_calls", None))


def _user_text_from_message(m: Any) -> str | None:
    """Plain text of a user message, or None when it carries none."""
    content = getattr(m, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for p in cast(list[Any], content):
            if isinstance(p, dict):
                text = cast(dict[str, Any], p).get("text")
                if text is not None:
                    parts.append(str(text))
        return " ".join(parts)
    return None


def _last_user_query_from_body(body: ChatCompletionRequest) -> str:
    has_tool_run = False
    for m in reversed(body.messages):
        if _message_has_tool_run(m):
            has_tool_run = True
        elif m.role == "user":
            if has_tool_run:
                return ""
            text = _user_text_from_message(m)
            if text is not None:
                return text
    return ""


def _non_streaming(text: str, body: ChatCompletionRequest,
                   tools: list[dict[str, Any]] | None,
                   flat: FlatPrompt, ids: _CompletionIds) -> dict[str, Any]:
    """Non-streaming completion, with optional tool-call reconstruction."""
    user_q = _last_user_query_from_body(body)
    if tools:
        tool_calls, remaining = extract_tool_calls(
            text, _available_tool_names(tools), user_query=user_q,
        )
        if tool_calls:
            return _tool_calls_payload(ids, remaining or "", tool_calls, flat.total_chars)
    return _completion_payload(ids, text, flat.total_chars)


@router.post("/v1/chat/completions", response_model=None)
async def chat_completions(body: ChatCompletionRequest, request: Request,
                           svc: Annotated[Services, Depends(get_services)]) -> dict[str, Any] | StreamingResponse:
    request.state.model = body.model  # logged even if it does not resolve
    spec = resolve_model(body.model, "chat")
    request.state.model = body.model or spec.id
    tools = _effective_tools(body)
    user_q = _last_user_query_from_body(body)
    tool_names = _available_tool_names(tools)
    log.info("chat_completions: stream=%s, tools=%s, tool_choice=%r, user_q=%r, msgs=%d",
             body.stream, tool_names, body.tool_choice, user_q, len(body.messages))
    flat = flatten_messages(
        [m.model_dump() for m in body.messages],
        tools=tools,
        tool_choice=body.tool_choice,
        overflow_threshold_chars=svc.settings.overflow_threshold_chars,
        overflow_keep_recent_chars=svc.settings.overflow_keep_recent_chars,
    )
    if not flat.text and not flat.images and not flat.attachments:
        message = "messages contain no text or images"
        raise InvalidRequest(message)

    req, cancel = await _build_chat_request(request, body, svc, flat, tools)
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    model_name = body.model or spec.id

    ids = _CompletionIds(completion_id, created, model_name)
    if not body.stream:
        # The driver's final reply text itself, not a join of streamed deltas.
        return _non_streaming(await svc.gateway.chat_complete(req), body, tools, flat, ids)

    return await _streaming(
        svc.gateway.chat_stream(req),
        _StreamCtx(svc, body, tools, flat, ids, cancel),
    )


@dataclass(frozen=True)
class _CompletionIds:
    """Identifiers shared by every completion response built in this module."""
    completion_id: str
    created: int
    model_name: str


@dataclass(frozen=True)
class _StreamCtx:
    """Bundle passed to the streaming SSE builders."""
    svc: Services
    body: ChatCompletionRequest
    tools: list[dict[str, Any]] | None
    flat: FlatPrompt
    ids: _CompletionIds
    cancel: asyncio.Event


def _chunk(ids: _CompletionIds, delta: dict[str, Any],
           finish: str | None = None) -> dict[str, Any]:
    return {
        "id": ids.completion_id, "object": "chat.completion.chunk",
        "created": ids.created, "model": ids.model_name,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


async def _stream_tools(stream: AsyncIterator[str], ctx: _StreamCtx,
                        first: str) -> AsyncIterator[bytes]:
    """Streamed chat with tool extraction (full output is buffered)."""
    produced = first or ""
    async for delta in stream:
        produced += delta
    user_q = _last_user_query_from_body(ctx.body)
    log.info("_stream_tools: produced len=%d, user_q=%r, text_preview=%r",
             len(produced), user_q, produced[:100])
    tool_calls, remaining = extract_tool_calls(
        produced, _available_tool_names(ctx.tools), user_query=user_q,
    )
    if tool_calls:
        yield _tool_calls_chunk(ctx.ids.completion_id, ctx.ids.created, ctx.ids.model_name,
                                remaining or "", tool_calls)
        yield _tool_calls_finish(ctx.ids.completion_id, ctx.ids.created, ctx.ids.model_name)
    else:
        yield _sse(_chunk(ctx.ids, {"role": "assistant", "content": produced}))
        yield _sse(_chunk(ctx.ids, {}, "stop"))
    if (ctx.body.stream_options or {}).get("include_usage"):
        yield _usage_chunk(ctx.ids.completion_id, ctx.ids.created, ctx.ids.model_name,
                           ctx.flat.total_chars, produced)


async def _stream_plain(stream: AsyncIterator[str], ctx: _StreamCtx,
                        first: str) -> AsyncIterator[bytes]:
    """Streamed chat without tool extraction (deltas are forwarded)."""
    produced = first or ""
    yield _sse(_chunk(ctx.ids, {"role": "assistant", "content": produced}))
    async for delta in stream:
        produced += delta
        yield _sse(_chunk(ctx.ids, {"content": delta}))
    yield _sse(_chunk(ctx.ids, {}, "stop"))
    if (ctx.body.stream_options or {}).get("include_usage"):
        yield _usage_chunk(ctx.ids.completion_id, ctx.ids.created, ctx.ids.model_name,
                           ctx.flat.total_chars, produced)


async def _stream_events(stream: AsyncIterator[str], ctx: _StreamCtx,
                         first: str | None) -> AsyncIterator[bytes]:
    # ``first`` is the pre-fetched first delta when heartbeats are disabled;
    # when enabled it is None and the first token is awaited here, after the
    # 200 (headers) has already been committed to the client.
    try:
        if first is None:
            first, heartbeats = await _collect_first(stream, ctx.svc)
            for beat in heartbeats:
                yield beat
        if ctx.tools:
            async for ev in _stream_tools(stream, ctx, first):
                yield ev
        else:
            async for ev in _stream_plain(stream, ctx, first):
                yield ev
    except Muse2APIError as exc:
        yield _sse(exc.to_body())
    except Exception:
        log.exception("stream crashed")
        yield _sse({"error": {"message": "internal error", "type": "server_error"}})
    finally:
        ctx.cancel.set()
        await stream.aclose()  # type: ignore[attr-defined]  # upstream stream is an async generator
    yield _sse("[DONE]")


async def _streaming(stream: AsyncIterator[str], ctx: _StreamCtx) -> StreamingResponse:
    """Build the streaming SSE response (with or without first-delta pre-fetch)."""
    # With stream_heartbeat_interval set (C4), the 200 goes out immediately and
    # ': keepalive' SSE comments are sent while the first token is pending;
    # upstream errors then surface as SSE error events instead of HTTP codes.
    if ctx.svc.settings.stream_heartbeat_interval > 0:
        return StreamingResponse(_stream_events(stream, ctx, None),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # Default: pull the first delta before committing to a 200 so that
    # account/upstream failures surface as proper HTTP errors instead of a
    # broken event stream.
    try:
        first = await anext(stream)
    except StopAsyncIteration:
        first = ""

    return StreamingResponse(_stream_events(stream, ctx, first),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})
