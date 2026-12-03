"""Read and write the Supabase `leads` table (see sql/leads.sql).

Same httpx + PostgREST pattern as logger.py, with one difference: these
functions RAISE on failure. A lost log line is a shame; a lost lead is a
real error, so callers must know about it (server.py turns it into a 502).
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx
from dotenv import load_dotenv

from logger import auth_headers

load_dotenv()

TABLE = "leads"
TIMEOUT_S = 10

# The columns save_lead writes. Anything else in the record is left out, so
# a stray key can't reach the database (SPEC: store only the form fields plus
# the research). id, created_at, status and approved_at come from the
# database defaults.
SAVED_COLUMNS = (
    "name", "email", "company", "website", "message",
    "research", "criteria", "score", "tier",
    "draft_subject", "draft_body", "draft_source", "stopped_reason",
)


class DbError(Exception):
    """Raised when Supabase isn't configured or a request fails."""


def save_lead(record: dict[str, Any]) -> str:
    """Insert one lead (status pending_approval) and return its new id."""
    row = {col: record[col] for col in SAVED_COLUMNS if col in record}
    rows = _request(
        "POST", params={"select": "id"}, json=row,
        # return=representation: send the inserted row back, so we learn the
        # id the database generated.
        prefer="return=representation",
    )
    return rows[0]["id"]


def get_lead(lead_id: str) -> dict[str, Any] | None:
    """Return the lead with this id, or None if there isn't one."""
    rows = _request("GET", params={"id": f"eq.{_check_id(lead_id)}", "select": "*"})
    return rows[0] if rows else None


def set_status(lead_id: str, status: str, approved_at: str | None = None) -> bool:
    """Move a lead out of pending_approval. Returns False if it wasn't pending.

    The status=eq.pending_approval filter makes this one atomic step in the
    database: if two people approve at once, only the first update matches a
    row, so a lead can never be approved twice or flip from rejected.
    """
    if status not in ("approved", "rejected"):
        raise ValueError(f"Unknown status: {status}")
    rows = _request(
        "PATCH",
        params={"id": f"eq.{_check_id(lead_id)}", "status": "eq.pending_approval", "select": "id"},
        json={"status": status, "approved_at": approved_at},
        prefer="return=representation",
    )
    return bool(rows)


def _check_id(lead_id: str) -> str:
    """Only real UUIDs go into a query, so a typo (or a crafted string like
    'x&status=eq.approved') can't change the filter."""
    try:
        return str(uuid.UUID(lead_id))
    except ValueError as e:
        raise DbError(f"Not a valid lead id: {lead_id!r}") from e


def _request(
    method: str, params: dict[str, str], json: Any = None, prefer: str | None = None
) -> list[dict[str, Any]]:
    """One PostgREST call. Returns the JSON rows; raises DbError on failure."""
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_KEY")
    if not url or not key:
        raise DbError("SUPABASE_URL / SUPABASE_KEY not set in .env")
    headers = auth_headers(key)
    if prefer:
        headers["Prefer"] = prefer
    try:
        resp = httpx.request(
            method, f"{url.rstrip('/')}/rest/v1/{TABLE}",
            params=params, json=json, headers=headers, timeout=TIMEOUT_S,
        )
        resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        # PostgREST explains what went wrong in the body (e.g. a failed
        # check constraint), which is far more useful than the status alone.
        raise DbError(f"Supabase {e.response.status_code}: {e.response.text[:300]}") from e
    except httpx.HTTPError as e:
        raise DbError(f"Supabase request failed: {e}") from e
    return resp.json()
