"""Log every agent run to the Supabase table `agent_runs`.

We call Supabase's REST API directly with httpx instead of installing the
supabase-py library. Supabase exposes each table at
    {SUPABASE_URL}/rest/v1/<table>
(this REST layer is called PostgREST), so inserting a row is one POST request.

Logging must never break the agent: if Supabase isn't configured or the
request fails, we print a warning and carry on.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from dotenv import load_dotenv

load_dotenv()

TABLE = "agent_runs"


def log_run(
    agent_name: str,
    input: str,
    output: str,
    tool_calls: list[dict[str, Any]],
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    latency_ms: int,
) -> None:
    """Insert one row into agent_runs. Never raises."""
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_KEY")
    if not url or not key:
        print("[logger] SUPABASE_URL / SUPABASE_KEY not set; skipping run log.")
        return

    row = {
        # created_at is filled in by the database (see sql/agent_runs.sql),
        # so every timestamp comes from one clock.
        "agent_name": agent_name,
        "input": input,
        "output": output,
        "tool_calls": tool_calls,  # stored as jsonb
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(cost_usd, 6),
        "latency_ms": latency_ms,
    }
    try:
        resp = httpx.post(
            f"{url.rstrip('/')}/rest/v1/{TABLE}",
            json=row,
            # Don't send the inserted row back to us; we don't need it.
            headers={**auth_headers(key), "Prefer": "return=minimal"},
            timeout=10,
        )
        resp.raise_for_status()  # turn 4xx/5xx responses into exceptions
    except httpx.HTTPError as e:
        print(f"[logger] Failed to log run to Supabase: {e}")


def auth_headers(key: str) -> dict[str, str]:
    """Build the Supabase auth headers for either key format.

    Shared with db.py, so both talk to Supabase the same way.

    New-format secret keys (`sb_secret_...`) are not JWTs. They go in the
    `apikey` header only: Supabase's gateway checks them and picks the
    database role itself. Putting one in `Authorization: Bearer` would make
    PostgREST try to decode it as a JWT and reject the request.

    Legacy keys (service_role, a JWT starting `eyJ...`) need both headers:
    `apikey` identifies the project, and the Bearer token decides which
    database role the request runs as.
    """
    headers = {"apikey": key}
    if not key.startswith("sb_"):
        headers["Authorization"] = f"Bearer {key}"
    return headers
