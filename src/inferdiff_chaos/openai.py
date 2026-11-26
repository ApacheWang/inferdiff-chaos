"""Deterministic wire fixtures for OpenAI Chat Completions and Responses."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import count
from typing import Any, TypeAlias

from .scenarios import Event, RequestContext

JsonObject: TypeAlias = dict[str, Any]

MULTIBYTE_TEXT = "吞吐量Δ=99.8% [🔥🚀🧪🌊]"
_DEFAULT_TEXT = ("Mock ", "response ", "from ", "inferdiff-chaos. 🌊")


def _compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _prompt(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    for item in reversed(value):
        if not isinstance(item, dict) or item.get("role") != "user":
            continue
        content = item.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                part["text"] for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
    return ""


def _budget(payload: JsonObject, *, responses_api: bool) -> int | None:
    if responses_api:
        value = payload.get("max_output_tokens")
    else:
        value = payload.get("max_completion_tokens", payload.get("max_tokens"))
    return value if type(value) is int and value > 0 else None


def _tool_result_seen(value: Any) -> bool:
    if isinstance(value, list):
        for item in reversed(value):
            if isinstance(item, dict):
                if item.get("role") == "user":
                    return False
                if item.get("role") == "tool" or item.get("type") == "function_call_output":
                    return True
    return False


def _text_parts(prompt: str) -> tuple[str, ...]:
    """Produce small stable answers and a longer stream for timing checks."""
    lower = prompt.casefold()
    if MULTIBYTE_TEXT in prompt:
        return ("吞吐量Δ=99.8% [", "🔥", "🚀", "🧪", "🌊]")
    if lower.startswith("output integers 01 through 25"):
        values = [f"{i:02d}" for i in range(1, 26)]
        return tuple(
            ("," if start else "") + ",".join(values[start:start + 5])
            for start in range(0, len(values), 5)
        )
    match = re.search(r"\breply (?:with (?:digits |the single word )?)?(42|ok|ready)\b", lower)
    if match:
        return (match[1].upper(),)
    if lower.startswith("echo:") and prompt[5:].strip():
        return tuple(re.findall(r"\S+\s*", prompt[5:].lstrip()[:1024]))
    return _DEFAULT_TEXT


def _example(schema: Any, depth: int = 0) -> Any:
    if not isinstance(schema, dict) or depth == 8:
        return None
    for key in ("const", "default"):
        if key in schema:
            return schema[key]
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if isinstance(properties, dict) and isinstance(required, list):
            return {
                key: _example(properties.get(key), depth + 1) for key in required if isinstance(key, str)
            }
        return {}
    defaults = {"array": [], "string": "mock", "integer": 1, "number": 1.0, "boolean": True}
    return defaults.get(kind) if isinstance(kind, str) else None


def _tool_arguments(name: str, tool: JsonObject) -> JsonObject:
    if name == "write_config":
        return {
            "service_name": "mock-service",
            "description": ("A deterministic configuration for testing a local mock service. " * 3)[:150],
            "endpoints": [f"https://example.test/api/{index}" for index in range(1, 5)],
        }
    example = _example(tool.get("parameters"))
    return example if isinstance(example, dict) else {}


def _select_tools(payload: JsonObject, prompt: str, *, tool_result_seen: bool) -> list[tuple[str, str]]:
    supplied = payload.get("tools")
    choice = payload.get("tool_choice", "auto")
    if not isinstance(supplied, list) or choice == "none":
        return []
    if choice == "auto" and tool_result_seen:
        return []
    tools = {}
    for item in supplied:
        if isinstance(item, dict) and item.get("type") == "function":
            tool = item.get("function", item)
            if isinstance(tool, dict) and isinstance(tool.get("name"), str):
                tools[tool["name"]] = tool
    if isinstance(choice, dict):
        tool_choice = choice.get("function", choice)
        name = tool_choice.get("name") if isinstance(tool_choice, dict) else None
        names = [name] if isinstance(name, str) and name in tools else []
    else:
        names = [name for name in tools if name in prompt]
        if not names and choice == "required":
            names = list(tools)

    parallel = payload.get("parallel_tool_calls") is not False
    if parallel and "get_node_status" in names and "node-a" in prompt and "node-b" in prompt:
        return [("get_node_status", _compact_json({"node": node})) for node in ("node-a", "node-b")]
    if parallel and len(names) == 1 and "parallel" in prompt.casefold():
        names *= 2
    return [(name, _compact_json(_tool_arguments(name, tools[name]))) for name in names[:2 if parallel else 1]]


@dataclass(frozen=True)
class _Output:
    text: tuple[str, ...] = ()
    tools: tuple[tuple[str, str], ...] = ()
    reasoning: tuple[str, ...] = ()
    clipped: bool = False
    lies_about_clip: bool = False
    tokens: int = 0


def _output(payload: JsonObject, context: RequestContext, *, responses_api: bool = False) -> _Output:
    input_value = payload.get("input" if responses_api else "messages")
    prompt = _prompt(input_value)
    budget = _budget(payload, responses_api=responses_api)
    faults = context.faults
    tools = _select_tools(payload, prompt, tool_result_seen=_tool_result_seen(input_value))
    if tools:
        fault = "c1-responses-lie" if responses_api else "c1-chat-lie"
        forced = len(tools) == 1 and fault in faults
        remaining = budget * 4 if budget is not None else None
        clipped_tools = []
        clipped = False
        for name, arguments in tools:
            if remaining == 0:
                break
            limit = min(len(arguments) - 1, remaining or len(arguments)) if forced else remaining
            partial = arguments[:limit]
            clipped |= len(partial) < len(arguments)
            clipped_tools.append((name, partial))
            if remaining is not None:
                remaining -= len(partial)
        clipped |= len(clipped_tools) != len(tools)
        tokens = (sum(len(arguments) for _, arguments in clipped_tools) + 3) // 4
        return _Output(tools=tuple(clipped_tools), clipped=clipped, lies_about_clip=forced, tokens=tokens)

    if payload.get("ignore_eos") is True and budget is not None:
        early_stop = (
            "c3-ignore-eos-early-stop" in faults
            and budget > 8
            and not any(payload.get(key) for key in ("stop", "stop_token_ids", "stop_regex"))
        )
        size = 8 if early_stop else min(budget, 512)
        values = [str(i) for i in range(1, size + 1)]
        text = tuple(
            (" " if start else "") + " ".join(values[start:start + 16])
            for start in range(0, size, 16)
        )
        return _Output(text=text, clipped=not early_stop, tokens=size)

    text = _text_parts(prompt)
    if not responses_api and "c2-reasoning-starved" in faults:
        template = payload.get("chat_template_kwargs")
        thinking_enabled = not isinstance(template, dict) or template.get("enable_thinking") is not False
        if thinking_enabled and text in (("42",), _DEFAULT_TEXT):
            reasoning = ("Considering the answer. ", "The reasoning exhausted the output budget.")
            return _Output(reasoning=reasoning, tokens=budget or 32)

    if "c6-utf8-corruption" in faults and any(not part.isascii() for part in text):
        text = tuple(part.replace("🌊", "\ufffd") for part in text)
        if not any("\ufffd" in part for part in text):
            text += ("\ufffd",)
    tokens = sum(max(1, len(part.split())) for part in text)
    if budget is not None and tokens > budget:
        words = tuple(re.findall(r"\S+\s*", "".join(text)))
        return _Output(text=words[:budget], clipped=True, tokens=budget)
    return _Output(text=text, tokens=tokens)


def _input_tokens(payload: JsonObject, input_key: str) -> int:
    wire = _compact_json(payload.get(input_key))
    if payload.get("tools"):
        wire += _compact_json(payload["tools"])
    return max(1, (len(wire) + 3) // 4)


def _chat_metadata(context: RequestContext) -> JsonObject:
    model = context.model
    fingerprint = "fp_inferdiff_chaos"
    if "c8-model-swap" in context.faults and context.seeded_request_number is not None:
        backend = context.seeded_request_number % 2 + 1
        model = f"{model}-backend-{backend}"
        fingerprint = f"{fingerprint}_{backend}"
    return {
        "id": f"chatcmpl-{context.request_id}",
        "created": context.created,
        "model": model,
        "system_fingerprint": fingerprint,
    }


def _chat_usage(payload: JsonObject, output: _Output) -> JsonObject:
    prompt_tokens = _input_tokens(payload, "messages")
    usage: JsonObject = {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": output.tokens,
        "total_tokens": prompt_tokens + output.tokens,
    }
    if output.reasoning:
        usage["completion_tokens_details"] = {"reasoning_tokens": output.tokens}
    return usage


def _finish_reason(output: _Output) -> str:
    if output.lies_about_clip:
        return "stop"
    if output.clipped:
        return "length"
    return "tool_calls" if output.tools else "stop"


def _chat_tool(context: RequestContext, index: int, name: str, arguments: str) -> JsonObject:
    return {
        "id": f"call_{context.request_id}_{index}",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def chat(payload: JsonObject, context: RequestContext) -> Iterator[Event]:
    output = _output(payload, context)
    base = {**_chat_metadata(context), "object": "chat.completion.chunk"}
    options = payload.get("stream_options")
    include_usage = isinstance(options, dict) and options.get("include_usage") is True
    if include_usage:
        base["usage"] = None

    def chunk(delta: JsonObject, finish: str | None = None) -> Event:
        return None, {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

    yield chunk({"role": "assistant", "content": ""})
    for text in output.text:
        yield chunk({"content": text})
    for text in output.reasoning:
        yield chunk({"reasoning_content": text})
    collide = "c5-tool-index-collision" in context.faults
    for index, (name, arguments) in enumerate(output.tools):
        wire_index = 0 if collide else index
        tool = _chat_tool(context, index, name, arguments[:32])
        yield chunk({"tool_calls": [{**tool, "index": wire_index}]})
        for start in range(32, len(arguments), 32):
            yield chunk({"tool_calls": [{
                "index": wire_index, "function": {"arguments": arguments[start:start + 32]},
            }]})
    yield chunk({}, _finish_reason(output))

    # Keep explicit fixed-budget accounting intact when testing usage loss on ordinary streams.
    missing = "c4-missing-usage" in context.faults and payload.get("ignore_eos") is not True
    if include_usage and not missing:
        yield None, {**base, "choices": [], "usage": _chat_usage(payload, output)}
    yield None, "[DONE]"


def chat_result(payload: JsonObject, context: RequestContext) -> JsonObject:
    output = _output(payload, context)
    message = {"role": "assistant", "content": "".join(output.text) or None}
    if output.tools:
        message["tool_calls"] = [
            _chat_tool(context, index, name, arguments) for index, (name, arguments) in enumerate(output.tools)
        ]
    if output.reasoning:
        message["reasoning_content"] = "".join(output.reasoning)
    return {
        **_chat_metadata(context),
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": _finish_reason(output)}],
        "usage": _chat_usage(payload, output),
    }


def _response_result(payload: JsonObject, context: RequestContext, output: _Output) -> JsonObject:
    status = "incomplete" if output.clipped and not output.lies_about_clip else "completed"
    items = [
        {
            "id": f"fc_{context.request_id}_{index}",
            "type": "function_call",
            "status": status,
            "call_id": f"call_{context.request_id}_{index}",
            "name": name,
            "arguments": arguments,
        }
        for index, (name, arguments) in enumerate(output.tools)
    ]
    if not items:
        items.append({
            "id": f"msg_{context.request_id}",
            "type": "message",
            "status": status,
            "role": "assistant",
            "content": [{"type": "output_text", "text": "".join(output.text), "annotations": [], "logprobs": []}],
        })
    input_tokens = _input_tokens(payload, "input")
    return {
        "id": f"resp_{context.request_id}",
        "object": "response",
        "created_at": context.created,
        "completed_at": context.created if status == "completed" else None,
        "status": status,
        "model": context.model,
        "error": None,
        "incomplete_details": {"reason": "max_output_tokens"} if status == "incomplete" else None,
        "instructions": payload.get("instructions"),
        "max_output_tokens": payload.get("max_output_tokens"),
        "metadata": payload.get("metadata", {}),
        "output": items,
        "parallel_tool_calls": payload.get("parallel_tool_calls", True),
        "previous_response_id": payload.get("previous_response_id"),
        "reasoning": payload.get("reasoning"),
        "store": payload.get("store", False),
        "temperature": payload.get("temperature", 1.0),
        "text": payload.get("text", {"format": {"type": "text"}}),
        "tool_choice": payload.get("tool_choice", "auto"),
        "tools": payload.get("tools", []),
        "top_p": payload.get("top_p", 1.0),
        "truncation": payload.get("truncation", "disabled"),
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens": output.tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": input_tokens + output.tokens,
        },
    }


def responses_result(payload: JsonObject, context: RequestContext) -> JsonObject:
    return _response_result(payload, context, _output(payload, context, responses_api=True))


def responses(payload: JsonObject, context: RequestContext) -> Iterator[Event]:
    output = _output(payload, context, responses_api=True)
    final = _response_result(payload, context, output)
    sequence = count()

    def event(kind: str, **fields: Any) -> Event:
        name = f"response.{kind}"
        return name, {"type": name, "sequence_number": next(sequence), **fields}

    initial = {**final, "status": "in_progress", "output": [], "usage": None,
               "incomplete_details": None, "completed_at": None}
    yield event("created", response=initial)
    yield event("in_progress", response=initial)
    for index, item in enumerate(final["output"]):
        identifiers = {"output_index": index, "item_id": item["id"]}
        if item["type"] == "function_call":
            started = {**item, "status": "in_progress", "arguments": ""}
            yield event("output_item.added", output_index=index, item=started)
            arguments = item["arguments"]
            for start in range(0, len(arguments), 32):
                yield event("function_call_arguments.delta", **identifiers, delta=arguments[start:start + 32])
            if not output.lies_about_clip:
                yield event("function_call_arguments.done", **identifiers, arguments=arguments, name=item["name"])
        else:
            started = {**item, "status": "in_progress", "content": []}
            yield event("output_item.added", output_index=index, item=started)
            part = item["content"][0]
            content_ids = {**identifiers, "content_index": 0}
            yield event("content_part.added", **content_ids, part={**part, "text": ""})
            for text in output.text:
                yield event("output_text.delta", **content_ids, delta=text, logprobs=[])
            yield event("output_text.done", **content_ids, text=part["text"], logprobs=[])
            yield event("content_part.done", **content_ids, part=part)
        yield event("output_item.done", output_index=index, item=item)
    yield event(final["status"], response=final)
