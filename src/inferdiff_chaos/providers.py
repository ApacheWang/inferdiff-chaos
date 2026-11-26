"""Synthetic Anthropic Messages and Gemini responses."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .scenarios import Event, RequestContext


_GREETING = ("Hello", " from", " inferdiff-chaos", ".")
_NUMBERS = ('{"numbers":[', "1", *(f",{n}" for n in range(2, 1001)), "]}")
_UNICODE_ARRAY = ("[", *(('"北",', '"🌊",') * 32), '"北"', "]")


def _positive_budget(value: object, fallback: int) -> int:
    return value if type(value) is int and value > 0 else fallback


def _fragments(tokens: tuple[str, ...]) -> Iterator[str]:
    width = max(1, (len(tokens) + 7) // 8)
    for offset in range(0, len(tokens), width):
        yield "".join(tokens[offset:offset + width])


def _anthropic_tool(payload: dict) -> dict | None:
    choice = payload.get("tool_choice")
    choice = choice if isinstance(choice, dict) else {}
    if choice.get("type") == "none":
        return None
    tools = payload.get("tools")
    if not isinstance(tools, list):
        return None
    name = choice.get("name")
    messages = payload.get("messages")
    if choice.get("type", "auto") == "auto" and isinstance(messages, list) and messages:
        latest = messages[-1]
        blocks = latest.get("content") if isinstance(latest, dict) else None
        if isinstance(blocks, list) and any(
            isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks
        ):
            return None
    for tool in tools:
        if isinstance(tool, dict) and isinstance(tool.get("name"), str):
            if name is None or name == tool["name"]:
                return tool
    return None


def _anthropic_content(payload: dict, context: RequestContext) -> tuple[dict, tuple[str, ...], str]:
    lie = "c9-anthropic-lie" in context.faults
    tool = _anthropic_tool(payload)
    if lie or tool is not None:
        name = tool["name"] if tool is not None else "record_numbers"
        block = {"type": "tool_use", "id": f"toolu_{context.request_id}", "name": name, "input": {}}
        tokens = _NUMBERS if lie or name == "record_numbers" else ("{", "}")
        natural_stop = "tool_use"
    else:
        block = {"type": "text", "text": ""}
        tokens = _GREETING
        natural_stop = "end_turn"

    budget = _positive_budget(payload.get("max_tokens"), 32 if lie else len(tokens) + 1)
    if lie:
        return block, tokens[:min(budget, len(tokens) - 1)], "end_turn"
    if budget <= len(tokens):
        return block, tokens[:budget], "max_tokens"
    return block, tokens, natural_stop


def _anthropic_message(context: RequestContext) -> dict:
    return {
        "id": f"msg_{context.request_id}",
        "type": "message",
        "role": "assistant",
        "model": context.model,
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 0},
    }


def _anthropic_event(kind: str, **fields: object) -> Event:
    return kind, {"type": kind, **fields}


def anthropic(payload: dict, context: RequestContext) -> Iterator[Event]:
    block, tokens, reason = _anthropic_content(payload, context)
    yield _anthropic_event("message_start", message=_anthropic_message(context))
    yield _anthropic_event("content_block_start", index=0, content_block=block)
    for fragment in _fragments(tokens):
        if block["type"] == "tool_use":
            delta = {"type": "input_json_delta", "partial_json": fragment}
        else:
            delta = {"type": "text_delta", "text": fragment}
        yield _anthropic_event("content_block_delta", index=0, delta=delta)
    yield _anthropic_event("content_block_stop", index=0)
    yield _anthropic_event(
        "message_delta",
        delta={"stop_reason": reason, "stop_sequence": None},
        usage={"output_tokens": len(tokens)},
    )
    yield _anthropic_event("message_stop")


def anthropic_result(payload: dict, context: RequestContext) -> dict:
    block, tokens, reason = _anthropic_content(payload, context)
    if block["type"] == "text":
        block["text"] = "".join(tokens)
    else:
        # The non-streaming Message schema requires an object even at a cutoff.
        try:
            block["input"] = json.loads("".join(tokens))
        except json.JSONDecodeError:
            pass
    message = _anthropic_message(context)
    message["content"] = [block]
    message["stop_reason"] = reason
    message["usage"]["output_tokens"] = len(tokens)
    return message


def _gemini_content(payload: dict, context: RequestContext) -> tuple[tuple[str, ...], str]:
    config = payload.get("generationConfig")
    config = config if isinstance(config, dict) else {}
    lie = "c10-gemini-lie" in context.faults
    if lie or _gemini_array_requested(payload.get("contents")):
        tokens = _UNICODE_ARRAY
    elif config.get("responseMimeType") == "application/json":
        tokens = ('{"message":', json.dumps("".join(_GREETING)), "}")
    else:
        tokens = _GREETING

    budget = _positive_budget(config.get("maxOutputTokens"), 32 if lie else len(tokens) + 1)
    if lie:
        return tokens[:min(budget, len(tokens) - 1)], "STOP"
    if budget <= len(tokens):
        return tokens[:budget], "MAX_TOKENS"
    return tokens, "STOP"


def _gemini_array_requested(contents: object) -> bool:
    if not isinstance(contents, list):
        return False
    for content in reversed(contents):
        if not isinstance(content, dict) or content.get("role", "user") != "user":
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            return False
        return any(
            isinstance(part, dict) and isinstance(part.get("text"), str)
            and "json array" in part["text"].lower()
            for part in parts
        )
    return False


def _gemini_chunk(
    context: RequestContext, text: str, finish_reason: str | None = None, output_tokens: int = 0
) -> dict:
    candidate = {"index": 0, "content": {"role": "model", "parts": [{"text": text}]}}
    chunk = {
        "responseId": context.request_id,
        "modelVersion": context.model,
        "candidates": [candidate],
    }
    if finish_reason is not None:
        candidate["finishReason"] = finish_reason
        chunk["usageMetadata"] = {
            "promptTokenCount": 12,
            "candidatesTokenCount": output_tokens,
            "totalTokenCount": 12 + output_tokens,
        }
    return chunk


def gemini(payload: dict, context: RequestContext, *, midstream_drop: bool = False) -> Iterator[Event]:
    tokens, reason = _gemini_content(payload, context)
    fragments = list(_fragments(tokens))
    if midstream_drop:
        for fragment in (fragments + [""])[:2]:
            yield None, _gemini_chunk(context, fragment)
        return
    for fragment in fragments[:-1]:
        yield None, _gemini_chunk(context, fragment)
    yield None, _gemini_chunk(context, fragments[-1], reason, len(tokens))


def gemini_result(payload: dict, context: RequestContext) -> dict:
    tokens, reason = _gemini_content(payload, context)
    return _gemini_chunk(context, "".join(tokens), reason, len(tokens))
