"""Thin wrapper around the LLM provider.

This is the ONLY file that imports a provider SDK. Everything else in the
project talks to `call_llm()` and the plain-Python shapes defined here, so to
switch providers later you rewrite this one file and nothing else.

Provider-neutral shapes used across the project:
  - messages: [{"role": "system" | "user" | "assistant", "content": ...}]
  - tools:    [{"name": str, "description": str, "parameters": <JSON schema>}]
  - tool calls come back as ToolCall(id, name, input)
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import anthropic
from dotenv import load_dotenv

# Read .env into environment variables. The Anthropic client then finds
# ANTHROPIC_API_KEY on its own, so the key never appears in code.
load_dotenv()

DEFAULT_MODEL = "claude-haiku-5-5"

# USD per 1 million tokens: (input, output). Anthropic first-party API rates
# as of November 2026. Prices change, so re-check Anthropic's pricing page
# when you add a model or before quoting costs in a README.
PRICES: dict[str, tuple[float, float]] = {
    # Haiku 5.5's rate applies to prompts up to 100K tokens; longer prompts
    # cost $0.50 / $2.50. estimate_cost() ignores that tier to stay simple.
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
}

# One client per process, created on first use. Reusing it reuses the HTTP
# connection pool (faster calls). Creating it lazily means `import llm` works
# even before you've set up .env, e.g. when running other parts of the code.
_client: anthropic.Anthropic | None = None


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


@dataclass
class ToolCall:
    id: str  # the provider's id; you must send it back with the tool's result
    name: str
    input: dict[str, Any]


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall]
    stop_reason: str  # e.g. "end_turn", "tool_use", "max_tokens", "refusal"
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    model: str
    # The assistant turn in the provider's own format. Append this to your
    # messages list as-is: it can contain blocks (like the model's thinking)
    # that the provider needs back unchanged on the next call.
    assistant_message: dict[str, Any] = field(repr=False, default_factory=dict)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Return the estimated USD cost of one call, or 0.0 for unknown models."""
    if model not in PRICES:
        return 0.0
    input_price, output_price = PRICES[model]
    return (input_tokens * input_price + output_tokens * output_price) / 1_000_000


def call_llm(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    model: str = DEFAULT_MODEL,
    max_tokens: int = 16000,
    tool_choice: str | None = None,
) -> LLMResponse:
    """Send one request to the model and return a provider-neutral response.

    tool_choice: None lets the model decide whether to call a tool. A tool's
    name forces the model to call exactly that tool on this turn, e.g. to
    make it submit its structured answer when the research budget runs out.
    """
    # Anthropic takes the system prompt as a separate `system` argument rather
    # than as a message, so pull a leading system message out of the list.
    system = None
    if messages and messages[0]["role"] == "system":
        system = messages[0]["content"]
        messages = messages[1:]

    kwargs: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system is not None:
        kwargs["system"] = system
    if tools:
        kwargs["tools"] = [_to_anthropic_tool(t) for t in tools]
    if tool_choice is not None:
        if not tools or tool_choice not in {t["name"] for t in tools}:
            # Fail here with a clear message rather than as an API error.
            raise ValueError(f"tool_choice {tool_choice!r} is not one of the tools passed")
        # Anthropic's format for "you must call this tool now".
        kwargs["tool_choice"] = {"type": "tool", "name": tool_choice}

    # perf_counter is a high-resolution clock meant for measuring durations
    # (unlike time.time(), it never jumps if the system clock changes).
    start = time.perf_counter()
    response = _get_client().messages.create(**kwargs)
    latency_ms = int((time.perf_counter() - start) * 1000)

    # The response content is a list of typed blocks. We only care about text
    # and tool_use here; other block types (e.g. thinking) are kept in
    # assistant_message so they go back to the API untouched.
    text = "".join(b.text for b in response.content if b.type == "text")
    tool_calls = [
        ToolCall(id=b.id, name=b.name, input=b.input)
        for b in response.content
        if b.type == "tool_use"
    ]

    usage = response.usage
    return LLMResponse(
        text=text,
        tool_calls=tool_calls,
        stop_reason=response.stop_reason or "",
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=estimate_cost(model, usage.input_tokens, usage.output_tokens),
        latency_ms=latency_ms,
        model=model,
        assistant_message={"role": "assistant", "content": response.content},
    )


def tool_results_message(results: list[tuple[ToolCall, str, bool]]) -> dict[str, Any]:
    """Build the message that hands tool results back to the model.

    `results` is a list of (tool_call, result_text, is_error). All results for
    one turn must go back together in a single message.
    """
    return {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": call.id,  # ties this result to the model's request
                "content": result,
                "is_error": is_error,
            }
            for call, result, is_error in results
        ],
    }


def _to_anthropic_tool(tool: dict[str, Any]) -> dict[str, Any]:
    """Convert a neutral tool definition into Anthropic's format."""
    return {
        "name": tool["name"],
        "description": tool["description"],
        "input_schema": tool["parameters"],  # Anthropic's name for the JSON schema
    }
