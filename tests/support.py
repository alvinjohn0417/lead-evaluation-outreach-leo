"""Shared helpers for the tests: a throwaway lead record and cleanup.

Tests that touch Supabase create real rows in `leads`, marked with TEST_MARKER
in the company name, and delete them afterwards. db.py deliberately has no
delete function (nothing in the app should delete leads), so the delete lives
here, in test code only.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from dotenv import load_dotenv

from logger import auth_headers

load_dotenv()

# Marks every row a test creates, so a leftover is easy to find and so the
# README's cost query can leave test runs out of the averages.
TEST_MARKER = "LEO-TEST"


def supabase_configured() -> bool:
    return bool(os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_KEY"))


def make_record(**overrides: Any) -> dict[str, Any]:
    """A complete, valid `leads` row as save_lead expects it."""
    record: dict[str, Any] = {
        "name": "Test Person",
        "email": "test@example.com",
        "company": f"{TEST_MARKER} Dental (delete me)",
        "website": "https://example.com",
        "message": "We miss patient calls after hours.",
        "research": {"summary": "test", "nothing_found": False,
                     "findings": [{"claim": "A test claim", "source_url": "https://example.com"}]},
        "criteria": {"mentions_pain": {"met": True, "reason": "test"}},
        "score": 25,
        "tier": "cold",
        "draft_subject": "Test subject",
        "draft_body": "Test body",
        "draft_source": "template",
        "stopped_reason": "complete",
        # v2 fields, matching a cold lead the agent chose to disqualify.
        "next_action": "disqualify",
        "next_action_reason": "test",
        "self_review": None,
    }
    record.update(overrides)
    return record


def delete_lead(lead_id: str) -> None:
    """Remove a test row. Raises if Supabase refuses, so a failed cleanup is visible.

    The lead's outbox rows go with it: outbox.lead_id is `on delete cascade`.
    """
    resp = httpx.delete(
        os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/leads",
        params={"id": f"eq.{lead_id}"},
        headers=auth_headers(os.environ["SUPABASE_KEY"]),
        timeout=10,
    )
    resp.raise_for_status()
