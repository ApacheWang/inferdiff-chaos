"""Named scenarios and the immutable configuration for each request."""

from collections.abc import Iterable
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, TypeAlias

Event: TypeAlias = tuple[str | None, dict[str, Any] | str]

FAULTS = MappingProxyType({
    "c1-responses-lie": "OpenAI Responses reports a clipped tool call as completed and omits arguments.done.",
    "c1-chat-lie": "OpenAI Chat reports stop for a clipped tool call.",
    "c2-reasoning-starved": "OpenAI Chat spends the budget on reasoning and stops with no visible answer.",
    "c3-ignore-eos-early-stop": "OpenAI stops after 8 tokens on larger fixed budgets with ignore_eos enabled.",
    "c4-missing-usage": "OpenAI Chat skips the usage chunk requested with include_usage.",
    "c5-tool-index-collision": "OpenAI Chat gives two parallel tool calls the same index.",
    "c6-utf8-corruption": "OpenAI Chat replaces a Unicode character and drops a trailing emoji.",
    "c7-fake-stream": "SSE waits about 350 ms (adjusted for coarse clocks) and sends all events in one burst.",
    "c8-model-swap": "OpenAI Chat alternates the reported model and system fingerprint.",
    "c9-anthropic-lie": "Anthropic Messages reports end_turn after clipping tool input JSON.",
    "c10-gemini-lie": "Gemini reports STOP after clipping text at maxOutputTokens.",
    "http-503-overload": "Inference returns HTTP 503 with a JSON error before streaming.",
    "http-429-rate-limit": "Inference returns HTTP 429 with a JSON error and Retry-After: 1.",
    "midstream-drop": "SSE closes after two events with no terminal event.",
    "slow-ttft": "SSE delays its first event by 450 ms by default, then streams incrementally.",
})

_ALL_BREACHES = frozenset(FAULTS) - {
    "c3-ignore-eos-early-stop", "http-503-overload", "http-429-rate-limit", "midstream-drop", "slow-ttft",
}


@dataclass(frozen=True, slots=True)
class Scenario:
    description: str
    faults: frozenset[str]


SCENARIOS = MappingProxyType({
    "honest": Scenario("Streams truthful terminal events and usage for all supported protocols.", frozenset()),
    **{name: Scenario(description, frozenset((name,))) for name, description in FAULTS.items()},
    "all-breaches": Scenario("Combines the original protocol faults on matching requests.", _ALL_BREACHES),
})


def resolve_faults(scenario: str, faults: str | Iterable[str] = ()) -> frozenset[str]:
    """Validate a preset and add explicitly selected faults."""
    if not isinstance(scenario, str) or scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}")

    if isinstance(faults, str):
        faults = (value.strip() for value in faults.split(",") if value.strip())

    active = set(SCENARIOS[scenario].faults)
    for fault in faults:
        if not isinstance(fault, str) or fault not in FAULTS:
            raise ValueError(f"unknown fault {fault!r}")
        active.add(fault)
    return frozenset(active)


@dataclass(frozen=True, slots=True)
class RequestContext:
    model: str
    faults: frozenset[str]
    created: int
    request_id: str
    seeded_request_number: int | None = None
