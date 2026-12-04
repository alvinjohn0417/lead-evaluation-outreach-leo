"""Read and write the Supabase `leads` and `outbox` tables (see sql/leads.sql).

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

LEADS = "leads"
OUTBOX = "outbox"
TIMEOUT_S = 10

# The columns save_lead writes. Anything else in the record is left out, so
# a stray key can't reach the database (SPEC: store only the form fields plus
# the research). id, created_at, status and approved_at come from the
# database defaults.
SAVED_COLUMNS = (
    "name", "email", "company", "website", "message",
    "research", "criteria", "score", "tier",
    "draft_subject", "draft_body", "draft_source", "stopped_reason",
    "next_action", "next_action_reason", "self_review",  # v2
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
    return _update_lead(lead_id, {"status": "eq.pending_approval"}, {"status": status, "approved_at": approved_at})


# --- v2: after approval ---------------------------------------------------------
# Every update below names the state it expects the lead to be in (e.g. still
# approved, no reply yet). If the lead moved on in the meantime, nothing
# matches and the function returns False instead of overwriting newer facts.

def mark_contacted(lead_id: str, at: str) -> bool:
    """Record when we last emailed an approved lead."""
    return _update_lead(lead_id, {"status": "eq.approved"}, {"last_contacted_at": at})


def set_follow_up(lead_id: str, at: str | None) -> bool:
    """Set (or clear, with None) when followup.py next looks at this lead.
    Only for approved leads that haven't replied: there's nothing to follow up
    on a lead that answered or was closed."""
    return _update_lead(
        lead_id, {"status": "eq.approved", "replied_at": "is.null"}, {"follow_up_at": at}
    )


def count_follow_up(lead_id: str, expected_count: int, next_at: str | None) -> bool:
    """Add 1 to follow_up_count and set the next follow_up_at, but only if the
    count is still `expected_count`. Two followup.py runs at once can't both
    count the same follow-up; the second one gets False. The database's own
    check (0-2) refuses a third even if the code had a bug."""
    return _update_lead(
        lead_id,
        {"status": "eq.approved", "replied_at": "is.null", "follow_up_count": f"eq.{int(expected_count)}"},
        {"follow_up_count": int(expected_count) + 1, "follow_up_at": next_at},
    )


def close_lead(lead_id: str, reason: str) -> bool:
    """End the conversation with an approved lead: no more follow-ups."""
    return _update_lead(
        lead_id, {"status": "eq.approved"},
        {"status": "closed", "closed_reason": reason, "follow_up_at": None},
    )


def record_reply(lead_id: str, at: str) -> bool:
    """The lead answered (set by a human with approve.py --replied). Stops
    follow-ups. Works on approved or closed leads, once."""
    return _update_lead(
        lead_id, {"status": "in.(approved,closed)", "replied_at": "is.null"},
        {"replied_at": at, "follow_up_at": None},
    )


def list_due_followups(now: str) -> list[dict[str, Any]]:
    """Approved leads with no reply whose follow_up_at is at or before `now`,
    oldest first. `now` is an ISO timestamp, passed in so tests can pick it."""
    return _request("GET", params={
        "status": "eq.approved",
        "replied_at": "is.null",
        "follow_up_at": f"lte.{now}",
        "order": "follow_up_at.asc",
        "select": "*",
    })


# --- v2: the outbox (simulated send) ---------------------------------------------

def insert_outbox(row: dict[str, Any]) -> str | None:
    """Add one email to the outbox. Returns its id, or None if this lead
    already has an email with that sequence number.

    on_conflict + ignore-duplicates turns a repeat insert into a no-op instead
    of an error, so a step that crashed halfway can simply be run again.
    """
    keys = ("lead_id", "sequence", "to_email", "subject", "body", "status", "approved_at", "sent_at")
    clean = {k: row[k] for k in keys if k in row}
    _check_id(str(clean.get("lead_id", "")))
    rows = _request(
        "POST", params={"on_conflict": "lead_id,sequence", "select": "id"}, json=clean,
        prefer="return=representation,resolution=ignore-duplicates", table=OUTBOX,
    )
    return rows[0]["id"] if rows else None


def get_outbox(outbox_id: str) -> dict[str, Any] | None:
    """Return the outbox row with this id, or None."""
    rows = _request("GET", params={"id": f"eq.{_check_id(outbox_id, 'outbox id')}", "select": "*"}, table=OUTBOX)
    return rows[0] if rows else None


def list_outbox(lead_id: str) -> list[dict[str, Any]]:
    """All emails for one lead, in the order they were (or would be) sent."""
    return _request(
        "GET", params={"lead_id": f"eq.{_check_id(lead_id)}", "order": "sequence.asc", "select": "*"},
        table=OUTBOX,
    )


def decide_outbox(outbox_id: str, status: str, at: str) -> bool:
    """A human approves or rejects a pending outbox email. Returns False if
    it wasn't pending. Same atomic filter as set_status.

    status:
      'sent'      simulated send (SEND_MODE=simulate): approved and "sent" at once.
      'approved'  v3, SEND_MODE=n8n: approved and handed to n8n; it becomes
                  'sent' only when n8n confirms (confirm_outbox_sent).
      'rejected'  never sent.
    """
    if status not in ("sent", "approved", "rejected"):
        raise ValueError(f"Unknown outbox status: {status}")
    changes: dict[str, Any] = {"status": status}
    if status == "sent":
        changes.update(approved_at=at, sent_at=at)
    elif status == "approved":
        changes["approved_at"] = at
    rows = _request(
        "PATCH",
        params={"id": f"eq.{_check_id(outbox_id, 'outbox id')}", "status": "eq.pending_approval", "select": "id"},
        json=changes, prefer="return=representation", table=OUTBOX,
    )
    return bool(rows)


def confirm_outbox_sent(outbox_id: str, at: str, sent_to: str) -> bool:
    """v3: n8n confirms that Gmail sent an approved email. Returns False if
    the row isn't 'approved' (never approved, rejected, or already
    confirmed), so a repeated confirmation changes nothing."""
    rows = _request(
        "PATCH",
        params={"id": f"eq.{_check_id(outbox_id, 'outbox id')}", "status": "eq.approved", "select": "id"},
        json={"status": "sent", "sent_at": at, "sent_to": sent_to},
        prefer="return=representation", table=OUTBOX,
    )
    return bool(rows)


def list_pending_outbox() -> list[dict[str, Any]]:
    """Every outbox email still waiting for a human, oldest first (v3: lets
    n8n re-send an approval prompt that got lost)."""
    return _list_outbox_by_status("pending_approval")


def list_awaiting_send() -> list[dict[str, Any]]:
    """v3: approved emails n8n hasn't confirmed as sent, oldest first. One
    that stays here means the Gmail send failed or was never confirmed."""
    return _list_outbox_by_status("approved")


def _list_outbox_by_status(status: str) -> list[dict[str, Any]]:
    return _request(
        "GET", params={"status": f"eq.{status}", "order": "created_at.asc", "select": "*"}, table=OUTBOX,
    )


# --- Helpers -----------------------------------------------------------------------

def _update_lead(lead_id: str, expect: dict[str, str], changes: dict[str, Any]) -> bool:
    """PATCH one lead, only if it matches the `expect` filters. True if it did."""
    rows = _request(
        "PATCH",
        params={"id": f"eq.{_check_id(lead_id)}", **expect, "select": "id"},
        json=changes, prefer="return=representation",
    )
    return bool(rows)


def _check_id(value: str, label: str = "lead id") -> str:
    """Only real UUIDs go into a query, so a typo (or a crafted string like
    'x&status=eq.approved') can't change the filter."""
    try:
        return str(uuid.UUID(value))
    except ValueError as e:
        raise DbError(f"Not a valid {label}: {value!r}") from e


def _request(
    method: str, params: dict[str, str], json: Any = None, prefer: str | None = None,
    table: str = LEADS,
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
            method, f"{url.rstrip('/')}/rest/v1/{table}",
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
