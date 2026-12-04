"""db.py's v2 functions and the database rules from sql/v2.sql.

These run against the real Supabase tables (skipped if Supabase isn't in
.env) with throwaway LEO-TEST leads, deleted afterwards. Deleting a lead also
deletes its outbox rows (on delete cascade), so tearDown checks that too.
No model calls: free and deterministic.
"""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from db import (
    DbError, close_lead, confirm_outbox_sent, count_follow_up, list_awaiting_send, decide_outbox, get_lead, get_outbox, insert_outbox,
    list_due_followups, list_outbox, list_pending_outbox, mark_contacted, record_reply, save_lead, set_follow_up,
    set_status,
)
from tests.support import delete_lead, make_record, supabase_configured

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class DbV2Test(unittest.TestCase):
    def setUp(self) -> None:
        self.created: list[str] = []

    def tearDown(self) -> None:
        for lead_id in self.created:
            delete_lead(lead_id)
            self.assertIsNone(get_lead(lead_id), "test lead was not cleaned up")
            self.assertEqual(list_outbox(lead_id), [], "outbox rows did not cascade")

    # --- helpers ----------------------------------------------------------------

    def new_lead(self, approved: bool = True, **overrides: Any) -> str:
        lead_id = save_lead(make_record(**overrides))
        self.created.append(lead_id)
        if approved:
            self.assertTrue(set_status(lead_id, "approved", iso(NOW)))
        return lead_id

    def lead(self, lead_id: str) -> dict[str, Any]:
        row = get_lead(lead_id)
        assert row is not None
        return row

    def outbox_row(self, lead_id: str, sequence: int = 0, **overrides: Any) -> dict[str, Any]:
        return {
            "lead_id": lead_id, "sequence": sequence, "to_email": "test@example.com",
            "subject": "Test subject", "body": "Test body", **overrides,
        }

    # --- leads: v2 columns ---------------------------------------------------------

    def test_v2_columns_saved_and_defaulted(self) -> None:
        lead_id = self.new_lead(approved=False, next_action="ask_clarifying_question",
                                self_review={"issues": ["too long"], "revised": True})
        row = self.lead(lead_id)
        self.assertEqual(row["next_action"], "ask_clarifying_question")
        self.assertEqual(row["self_review"], {"issues": ["too long"], "revised": True})
        self.assertEqual(row["follow_up_count"], 0)
        for col in ("follow_up_at", "last_contacted_at", "replied_at", "closed_reason"):
            self.assertIsNone(row[col], col)

    def test_research_more_is_never_a_saved_action(self) -> None:
        with self.assertRaises(DbError):
            self.new_lead(approved=False, next_action="research_more")

    def test_follow_up_due_query(self) -> None:
        due = self.new_lead()
        later = self.new_lead()
        replied = self.new_lead()
        pending = self.new_lead(approved=False)
        set_follow_up(due, iso(NOW - timedelta(days=1)))
        set_follow_up(later, iso(NOW + timedelta(days=1)))
        set_follow_up(replied, iso(NOW - timedelta(days=1)))
        record_reply(replied, iso(NOW))
        # A lead still pending approval can't get a follow-up date at all.
        self.assertFalse(set_follow_up(pending, iso(NOW - timedelta(days=1))))

        ids = {row["id"] for row in list_due_followups(iso(NOW))}
        self.assertIn(due, ids)
        self.assertNotIn(later, ids)
        self.assertNotIn(replied, ids)
        self.assertNotIn(pending, ids)

    def test_mark_contacted_only_when_approved(self) -> None:
        pending = self.new_lead(approved=False)
        self.assertFalse(mark_contacted(pending, iso(NOW)))
        approved = self.new_lead()
        self.assertTrue(mark_contacted(approved, iso(NOW)))
        self.assertIsNotNone(self.lead(approved)["last_contacted_at"])

    def test_count_follow_up_is_atomic_and_capped(self) -> None:
        lead_id = self.new_lead()
        self.assertTrue(count_follow_up(lead_id, 0, iso(NOW)))
        # A second runner that also read count=0 loses: nothing changes.
        self.assertFalse(count_follow_up(lead_id, 0, iso(NOW)))
        self.assertTrue(count_follow_up(lead_id, 1, iso(NOW)))
        self.assertEqual(self.lead(lead_id)["follow_up_count"], 2)
        # Even if code tried a 3rd, the database's check (0-2) refuses it.
        with self.assertRaises(DbError):
            count_follow_up(lead_id, 2, iso(NOW))
        self.assertEqual(self.lead(lead_id)["follow_up_count"], 2)

    def test_close_then_reply(self) -> None:
        lead_id = self.new_lead()
        set_follow_up(lead_id, iso(NOW))
        self.assertTrue(close_lead(lead_id, "no reply after 2 follow-ups"))
        row = self.lead(lead_id)
        self.assertEqual((row["status"], row["closed_reason"], row["follow_up_at"]),
                         ("closed", "no reply after 2 follow-ups", None))
        self.assertFalse(close_lead(lead_id, "again"))  # already closed
        # A late reply to a closed lead is still worth recording, once.
        self.assertTrue(record_reply(lead_id, iso(NOW)))
        self.assertFalse(record_reply(lead_id, iso(NOW)))

    def test_reply_stops_follow_ups(self) -> None:
        lead_id = self.new_lead()
        set_follow_up(lead_id, iso(NOW))
        self.assertTrue(record_reply(lead_id, iso(NOW)))
        self.assertIsNone(self.lead(lead_id)["follow_up_at"])
        self.assertFalse(set_follow_up(lead_id, iso(NOW)))  # replied: no new date

    def test_reply_needs_approved_or_closed(self) -> None:
        self.assertFalse(record_reply(self.new_lead(approved=False), iso(NOW)))

    def test_closed_status_is_allowed(self) -> None:
        # v1's check didn't allow 'closed'; sql/v2.sql widened it.
        lead_id = self.new_lead()
        self.assertTrue(close_lead(lead_id, "test"))

    # --- outbox ---------------------------------------------------------------------

    def test_insert_outbox_is_idempotent(self) -> None:
        lead_id = self.new_lead()
        first = insert_outbox(self.outbox_row(lead_id, status="sent", approved_at=iso(NOW), sent_at=iso(NOW)))
        self.assertIsNotNone(first)
        # Same lead + sequence again (a re-run after a crash): no second email.
        self.assertIsNone(insert_outbox(self.outbox_row(lead_id, body="different", status="sent",
                                                        approved_at=iso(NOW), sent_at=iso(NOW))))
        rows = list_outbox(lead_id)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["body"], "Test body")  # the first one stands

    def test_outbox_cannot_be_sent_without_approval(self) -> None:
        lead_id = self.new_lead()
        with self.assertRaises(DbError):
            insert_outbox(self.outbox_row(lead_id, status="sent", sent_at=iso(NOW)))  # no approved_at
        with self.assertRaises(DbError):
            insert_outbox(self.outbox_row(lead_id, status="sent", approved_at=iso(NOW)))  # no sent_at
        self.assertEqual(list_outbox(lead_id), [])

    def test_outbox_sequence_capped(self) -> None:
        lead_id = self.new_lead()
        with self.assertRaises(DbError):
            insert_outbox(self.outbox_row(lead_id, sequence=3))

    def test_outbox_needs_an_existing_lead(self) -> None:
        with self.assertRaises(DbError):
            insert_outbox(self.outbox_row("00000000-0000-0000-0000-000000000000"))

    def test_decide_outbox(self) -> None:
        lead_id = self.new_lead()
        approve_id = insert_outbox(self.outbox_row(lead_id, sequence=1))
        reject_id = insert_outbox(self.outbox_row(lead_id, sequence=2))
        assert approve_id and reject_id
        self.assertEqual(get_outbox(approve_id)["status"], "pending_approval")  # the default

        self.assertTrue(decide_outbox(approve_id, "sent", iso(NOW)))
        row = get_outbox(approve_id)
        assert row is not None
        self.assertEqual(row["status"], "sent")
        self.assertIsNotNone(row["approved_at"])
        self.assertIsNotNone(row["sent_at"])
        # Already sent: can't be rejected or sent again.
        self.assertFalse(decide_outbox(approve_id, "rejected", iso(NOW)))
        self.assertFalse(decide_outbox(approve_id, "sent", iso(NOW)))

        self.assertTrue(decide_outbox(reject_id, "rejected", iso(NOW)))
        row = get_outbox(reject_id)
        assert row is not None
        self.assertEqual((row["status"], row["sent_at"]), ("rejected", None))
        self.assertFalse(decide_outbox(reject_id, "sent", iso(NOW)))

    def test_list_pending_outbox(self) -> None:
        lead_id = self.new_lead()
        first = insert_outbox(self.outbox_row(lead_id, sequence=1))
        second = insert_outbox(self.outbox_row(lead_id, sequence=2))
        assert first and second
        ours = [o["id"] for o in list_pending_outbox() if o["lead_id"] == lead_id]
        self.assertEqual(ours, [first, second])  # oldest first
        decide_outbox(first, "sent", iso(NOW))
        ours = [o["id"] for o in list_pending_outbox() if o["lead_id"] == lead_id]
        self.assertEqual(ours, [second])

    # --- v3 (sql/v3.sql) -------------------------------------------------------

    def test_approved_then_confirmed_sent_once(self) -> None:
        lead_id = self.new_lead()
        outbox_id = insert_outbox(self.outbox_row(lead_id, sequence=1))
        assert outbox_id
        self.assertFalse(confirm_outbox_sent(outbox_id, iso(NOW), "me@example.com"))  # not approved yet

        self.assertTrue(decide_outbox(outbox_id, "approved", iso(NOW)))
        row = get_outbox(outbox_id)
        assert row is not None
        self.assertEqual((row["status"], row["sent_at"], row["sent_to"]), ("approved", None, None))
        self.assertIsNotNone(row["approved_at"])
        self.assertIn(outbox_id, [o["id"] for o in list_awaiting_send()])

        self.assertTrue(confirm_outbox_sent(outbox_id, iso(NOW), "me@example.com"))
        row = get_outbox(outbox_id)
        assert row is not None
        self.assertEqual((row["status"], row["sent_to"]), ("sent", "me@example.com"))
        self.assertIsNotNone(row["sent_at"])
        self.assertNotIn(outbox_id, [o["id"] for o in list_awaiting_send()])
        self.assertFalse(confirm_outbox_sent(outbox_id, iso(NOW), "me@example.com"))  # only once

    def test_database_refuses_approved_without_approved_at(self) -> None:
        lead_id = self.new_lead()
        with self.assertRaises(DbError):
            insert_outbox(self.outbox_row(lead_id, status="approved"))

    def test_bad_ids_raise_before_any_query(self) -> None:
        for call in (
            lambda: get_outbox("x&status=eq.sent"),
            lambda: decide_outbox("nope", "sent", iso(NOW)),
            lambda: insert_outbox(self.outbox_row("x&id=gt.0")),
            lambda: close_lead("nope", "x"),
        ):
            with self.assertRaises(DbError):
                call()
        with self.assertRaises(ValueError):
            decide_outbox("00000000-0000-0000-0000-000000000000", "pending_approval", iso(NOW))

    def test_outbox_rls_blocks_anonymous_access(self) -> None:
        # With RLS on and no policies, a request without the secret key gets
        # nothing. We send only the project URL (no key) and expect a refusal.
        import os
        resp = httpx.get(os.environ["SUPABASE_URL"].rstrip("/") + "/rest/v1/outbox", timeout=10)
        self.assertIn(resp.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
