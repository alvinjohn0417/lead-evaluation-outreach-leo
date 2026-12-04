"""memory_store's v3 functions follow the same rules as the database.

The server and decisions tests run against memory_store, so if it were more
lenient than Supabase, those tests would pass while the real thing refused.
These tests pin the rules down. Offline and free.
"""

from __future__ import annotations

import unittest
from typing import Any

from db import DbError
from store import memory_store

AT = "2026-12-04T12:00:00+00:00"
LEAD_ID = "11111111-1111-1111-1111-111111111111"


def lead(**overrides: Any) -> dict[str, Any]:
    return {"id": LEAD_ID, "status": "pending_approval", "email": "ana@example.com", **overrides}


def email(**overrides: Any) -> dict[str, Any]:
    return {"lead_id": LEAD_ID, "sequence": 1, "to_email": "ana@example.com",
            "subject": "Checking in", "body": "Hi", **overrides}


class SetStatusTest(unittest.TestCase):
    def test_only_a_pending_lead_changes_once(self) -> None:
        store = memory_store([lead()])
        self.assertTrue(store.set_status(LEAD_ID, "approved", AT))
        self.assertEqual(store.get_lead(LEAD_ID)["status"], "approved")  # type: ignore[index]
        self.assertFalse(store.set_status(LEAD_ID, "approved", AT))  # never twice
        self.assertFalse(store.set_status(LEAD_ID, "rejected"))  # never flips

    def test_unknown_lead_and_status(self) -> None:
        store = memory_store([lead()])
        self.assertFalse(store.set_status("nope", "approved", AT))
        with self.assertRaises(ValueError):
            store.set_status(LEAD_ID, "closed")


class RecordReplyTest(unittest.TestCase):
    def test_only_approved_or_closed_and_once(self) -> None:
        store = memory_store([lead()])
        self.assertFalse(store.record_reply(LEAD_ID, AT))  # never emailed
        store = memory_store([lead(status="approved", follow_up_at=AT)])
        self.assertTrue(store.record_reply(LEAD_ID, AT))
        row = store.get_lead(LEAD_ID)
        assert row is not None
        self.assertEqual((row["replied_at"], row["follow_up_at"]), (AT, None))
        self.assertFalse(store.record_reply(LEAD_ID, AT))
        self.assertTrue(memory_store([lead(status="closed")]).record_reply(LEAD_ID, AT))


class OutboxDecisionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = memory_store([lead(status="approved")])
        outbox_id = self.store.insert_outbox(email())
        assert outbox_id is not None
        self.outbox_id = outbox_id

    def test_get_and_list_pending(self) -> None:
        row = self.store.get_outbox(self.outbox_id)
        assert row is not None
        self.assertEqual(row["status"], "pending_approval")
        self.assertIsNone(self.store.get_outbox("nope"))
        self.assertEqual([o["id"] for o in self.store.list_pending_outbox()], [self.outbox_id])

    def test_send_once_then_not_pending(self) -> None:
        self.assertTrue(self.store.decide_outbox(self.outbox_id, "sent", AT))
        row = self.store.get_outbox(self.outbox_id)
        assert row is not None
        self.assertEqual((row["status"], row["approved_at"], row["sent_at"]), ("sent", AT, AT))
        self.assertFalse(self.store.decide_outbox(self.outbox_id, "sent", AT))
        self.assertFalse(self.store.decide_outbox(self.outbox_id, "rejected", AT))
        self.assertEqual(self.store.list_pending_outbox(), [])

    def test_reject_sets_no_times(self) -> None:
        self.assertTrue(self.store.decide_outbox(self.outbox_id, "rejected", AT))
        row = self.store.get_outbox(self.outbox_id)
        assert row is not None
        self.assertEqual((row["status"], row["sent_at"]), ("rejected", None))

    def test_approved_then_confirmed_once(self) -> None:
        self.assertFalse(self.store.confirm_outbox_sent(self.outbox_id, AT, "me@example.com"))
        self.assertTrue(self.store.decide_outbox(self.outbox_id, "approved", AT))
        self.assertEqual([o["id"] for o in self.store.list_awaiting_send()], [self.outbox_id])
        row = self.store.get_outbox(self.outbox_id)
        assert row is not None
        self.assertEqual((row["status"], row["approved_at"], row["sent_at"]), ("approved", AT, None))
        self.assertTrue(self.store.confirm_outbox_sent(self.outbox_id, AT, "me@example.com"))
        row = self.store.get_outbox(self.outbox_id)
        assert row is not None
        self.assertEqual((row["status"], row["sent_at"], row["sent_to"]), ("sent", AT, "me@example.com"))
        self.assertFalse(self.store.confirm_outbox_sent(self.outbox_id, AT, "me@example.com"))
        self.assertEqual(self.store.list_awaiting_send(), [])

    def test_approved_row_needs_approved_at(self) -> None:
        with self.assertRaises(DbError):
            self.store.insert_outbox(email(sequence=2, status="approved"))

    def test_unknown_status(self) -> None:
        with self.assertRaises(ValueError):
            self.store.decide_outbox(self.outbox_id, "pending_approval", AT)


if __name__ == "__main__":
    unittest.main()
