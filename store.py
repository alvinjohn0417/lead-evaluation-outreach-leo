"""The database functions the post-approval and follow-up agents use, as one
swappable bundle.

`db_store()` is the real thing (Supabase, via db.py). `memory_store()` keeps
everything in Python dicts and follows the same rules as the database (only
approved leads change, one email per sequence number, "sent" needs approval),
so the evals and offline tests can run the agents without touching Supabase.

Why a bundle of functions instead of a class with methods? It's the smallest
thing that works: the agents only call these functions, and a test can swap
any one of them (e.g. to simulate an outage) without subclassing anything.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import db
from db import DbError


@dataclass
class Store:
    get_lead: Callable[[str], dict[str, Any] | None]
    list_outbox: Callable[[str], list[dict[str, Any]]]
    insert_outbox: Callable[[dict[str, Any]], str | None]
    mark_contacted: Callable[[str, str], bool]
    set_follow_up: Callable[[str, str | None], bool]
    # Used by followup.py:
    list_due_followups: Callable[[str], list[dict[str, Any]]]
    count_follow_up: Callable[[str, int, str | None], bool]
    close_lead: Callable[[str, str], bool]


def db_store() -> Store:
    return Store(
        get_lead=db.get_lead,
        list_outbox=db.list_outbox,
        insert_outbox=db.insert_outbox,
        mark_contacted=db.mark_contacted,
        set_follow_up=db.set_follow_up,
        list_due_followups=db.list_due_followups,
        count_follow_up=db.count_follow_up,
        close_lead=db.close_lead,
    )


def memory_store(leads: list[dict[str, Any]]) -> Store:
    """An in-memory Store holding copies of `leads` (each needs an "id")."""
    rows: dict[str, dict[str, Any]] = {lead["id"]: dict(lead) for lead in leads}
    outbox: list[dict[str, Any]] = []

    def get_lead(lead_id: str) -> dict[str, Any] | None:
        row = rows.get(lead_id)
        return dict(row) if row else None

    def list_outbox(lead_id: str) -> list[dict[str, Any]]:
        return sorted((dict(o) for o in outbox if o["lead_id"] == lead_id), key=lambda o: o["sequence"])

    def insert_outbox(row: dict[str, Any]) -> str | None:
        # The same rules sql/v2.sql gives the outbox table.
        if row.get("lead_id") not in rows:
            raise DbError("outbox.lead_id must reference an existing lead")
        if not 0 <= row.get("sequence", -1) <= 2:
            raise DbError("outbox.sequence must be 0-2")
        if row.get("status") == "sent" and not (row.get("approved_at") and row.get("sent_at")):
            raise DbError("a sent outbox row needs approved_at and sent_at")
        if any(o["lead_id"] == row["lead_id"] and o["sequence"] == row["sequence"] for o in outbox):
            return None  # like on_conflict ignore-duplicates
        new = {"id": str(uuid.uuid4()), "status": "pending_approval", "approved_at": None, "sent_at": None, **row}
        outbox.append(new)
        return new["id"]

    def mark_contacted(lead_id: str, at: str) -> bool:
        row = rows.get(lead_id)
        if not row or row.get("status") != "approved":
            return False
        row["last_contacted_at"] = at
        return True

    def set_follow_up(lead_id: str, at: str | None) -> bool:
        row = rows.get(lead_id)
        if not row or row.get("status") != "approved" or row.get("replied_at"):
            return False
        row["follow_up_at"] = at
        return True

    def list_due_followups(now: str) -> list[dict[str, Any]]:
        # Compare as datetimes, not strings: "+00:00" and "Z" spell the same
        # moment differently, and a string comparison would get that wrong.
        cutoff = datetime.fromisoformat(now)
        due = [
            dict(r) for r in rows.values()
            if r.get("status") == "approved" and not r.get("replied_at")
            and r.get("follow_up_at") and datetime.fromisoformat(r["follow_up_at"]) <= cutoff
        ]
        return sorted(due, key=lambda r: datetime.fromisoformat(r["follow_up_at"]))

    def count_follow_up(lead_id: str, expected_count: int, next_at: str | None) -> bool:
        row = rows.get(lead_id)
        if not row or row.get("status") != "approved" or row.get("replied_at"):
            return False
        if row.get("follow_up_count", 0) != expected_count:
            return False
        if expected_count + 1 > 2:
            raise DbError("leads.follow_up_count must be 0-2")  # the database's check
        row["follow_up_count"] = expected_count + 1
        row["follow_up_at"] = next_at
        return True

    def close_lead(lead_id: str, reason: str) -> bool:
        row = rows.get(lead_id)
        if not row or row.get("status") != "approved":
            return False
        row.update(status="closed", closed_reason=reason, follow_up_at=None)
        return True

    return Store(get_lead, list_outbox, insert_outbox, mark_contacted, set_follow_up,
                 list_due_followups, count_follow_up, close_lead)
