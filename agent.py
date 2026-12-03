"""Example agent: a calculator assistant.

Replace AGENT_NAME, SYSTEM_PROMPT, TOOLS and the tool functions when you copy
this template for a new agent. Keep run_agent()'s signature, because
evals/run.py calls it.

Usage:  py agent.py "what is 17 * 23?"
"""

from __future__ import annotations

import ast
import operator
import sys
import time
from typing import Any, Callable

from llm import DEFAULT_MODEL, ToolCall, call_llm, tool_results_message
from logger import log_run

AGENT_NAME = "calculator-agent"
MODEL = DEFAULT_MODEL  # e.g. "claude-sonnet-5-5" if this agent needs more capability
MAX_TURNS = 5  # safety cap: stops a confused model from looping forever

SYSTEM_PROMPT = (
    "You are a helpful assistant. For any arithmetic, use the calculator tool "
    "rather than computing in your head. Answer concisely."
)

# Tools in the provider-neutral shape llm.py expects. `parameters` is a JSON
# schema describing the arguments the model must send.
TOOLS: list[dict[str, Any]] = [
    {
        "name": "calculator",
        "description": "Evaluate an arithmetic expression using + - * / ** and parentheses.",
        "parameters": {
            "type": "object",
            "properties": {
                "expression": {"type": "string", "description": "e.g. '17 * 23'"}
            },
            "required": ["expression"],
        },
    }
]


# --- Tool implementations ---------------------------------------------------

# Allowed operators for the calculator. We parse the expression ourselves
# instead of calling eval(): eval() would run ANY Python the model sends.
_OPS: dict[type, Callable[..., float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
    ast.USub: operator.neg,
}


def calculator(expression: str) -> str:
    def evaluate(node: ast.AST) -> float:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](evaluate(node.left), evaluate(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](evaluate(node.operand))
        raise ValueError(f"Unsupported expression: {expression!r}")

    # mode="eval" parses a single expression (not statements) into a tree.
    result = evaluate(ast.parse(expression, mode="eval").body)
    return str(result)


# Maps tool names (as the model sees them) to Python functions.
TOOL_FUNCTIONS: dict[str, Callable[..., str]] = {"calculator": calculator}


def run_tool(call: ToolCall) -> tuple[str, bool]:
    """Run one tool call. Returns (result_text, is_error)."""
    func = TOOL_FUNCTIONS.get(call.name)
    if func is None:
        return f"Unknown tool: {call.name}", True
    try:
        # **call.input unpacks {"expression": "1+1"} into expression="1+1"
        return func(**call.input), False
    except Exception as e:
        # Send the error back to the model instead of crashing: it can often
        # fix its input and try again.
        return f"Error: {e}", True


# --- Agent loop -------------------------------------------------------------

def run_agent(user_input: str) -> str:
    """Run the agent on one input and return its final answer."""
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_input},
    ]
    tool_log: list[dict[str, Any]] = []
    input_tokens = output_tokens = 0
    cost_usd = 0.0
    output = ""
    start = time.perf_counter()

    # The tool-use loop: the model either answers (we're done) or asks for
    # tools. We run the tools, send results back, and ask again.
    for _ in range(MAX_TURNS):
        response = call_llm(messages, tools=TOOLS, model=MODEL)
        input_tokens += response.input_tokens
        output_tokens += response.output_tokens
        cost_usd += response.cost_usd
        messages.append(response.assistant_message)

        if not response.tool_calls:
            output = response.text
            if response.stop_reason == "refusal":
                output = output or "[The model declined this request.]"
            break

        results = []
        for call in response.tool_calls:
            result, is_error = run_tool(call)
            results.append((call, result, is_error))
            tool_log.append({"name": call.name, "input": call.input, "output": result})
        messages.append(tool_results_message(results))
    else:
        # A for-loop's `else` runs only if the loop never hit `break`.
        output = f"[Stopped after {MAX_TURNS} turns without a final answer.]"

    log_run(
        agent_name=AGENT_NAME,
        input=user_input,
        output=output,
        tool_calls=tool_log,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_usd=cost_usd,
        latency_ms=int((time.perf_counter() - start) * 1000),
    )
    return output


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit('Usage: py agent.py "your question"')
    print(run_agent(" ".join(sys.argv[1:])))
