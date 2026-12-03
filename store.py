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


def db_store() -> Store:
    return Store(
        get_lead=db.get_lead,
        list_outbox=db.list_outbox,
        insert_outbox=db.insert_outbox,
        mark_contacted=db.mark_contacted,
        set_follow_up=db.set_follow_up,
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

    return Store(get_lead, list_outbox, insert_outbox, mark_contacted, set_follow_up)
