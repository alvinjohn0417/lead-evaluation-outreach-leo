# Project conventions

This is a minimal Python template for AI agents. No frameworks: just the Anthropic SDK, python-dotenv and httpx.

## Code
- Python 3.11+. Use type hints on every function signature.
- Keep functions small, doing one thing each. Prefer plain functions and dataclasses to classes with state.
- Explain non-obvious code in comments. The owner is learning, so say *why* something is done, not just what it does.
- No new dependencies without a clear reason. Ask first.

## Structure
- `llm.py` is the only file that imports a provider SDK (`anthropic`). Everything else uses `call_llm()` and its neutral shapes (messages, tools, `ToolCall`, `LLMResponse`), so switching providers means rewriting one file.
- `agent.py` holds the agent: prompt, tools, and `run_agent(user_input) -> str`. Keep that signature, because the evals call it.
- Model choice lives in `MODEL` in `agent.py`. Every model used must have an entry in `PRICES` in `llm.py`, or its cost is logged as 0.

## Rules
- No secrets in code. Keys come from `.env` (gitignored). Add any new key to `.env.example` with an empty value.
- Every agent run logs through `logger.log_run()`, exactly once per run.
- Every new feature or tool gets at least one case in `evals/cases.json`.
- Run `py -m evals.run` before committing. It exits non-zero if any case fails.

## Commands (Windows: `python` isn't on PATH, use `py`)
- Run the agent: `py agent.py "question"`
- Run the evals: `py -m evals.run`
