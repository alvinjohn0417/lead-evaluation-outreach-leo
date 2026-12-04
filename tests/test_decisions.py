"""decisions.py: the approval rules shared by approve.py and server.py.

Offline, against memory_store (tests/test_store.py checks it follows the
database's rules). tests/test_approve.py covers the same rules end to end
against Supabase through the CLI.
"""

from __future__ import annotations

import unittest
from typing import Any

from decisions import (
    CONFLICT, NOT_FOUND, OK, REFUSED, check_lead_pending, confirm_sent, decide_lead, decide_outbox_email,
    record_replied,
)
from store import Store, memory_store

NOW = "2026-12-04T12:00:00+00:00"
LEAD_ID = "11111111-1111-1111-1111-111111111111"


def lead(**overrides: Any) -> dict[str, Any]:
    return {"id": LEAD_ID, "status": "pending_approval", "company": "Acme Dental",
            "email": "ana@example.com", **overrides}


def with_follow_up(store: Store) -> str:
    outbox_id = store.insert_outbox({"lead_id": LEAD_ID, "sequence": 1, "to_email": "ana@example.com",
                                     "subject": "Checking in", "body": "Hi"})
    assert outbox_id is not None
    return outbox_id


class DecideLeadTest(unittest.TestCase):
    def test_approve_once(self) -> None:
        store = memory_store([lead()])
        self.assertEqual(check_lead_pending(LEAD_ID, store).code, OK)
        outcome = decide_lead(LEAD_ID, True, store, NOW)
        self.assertEqual((outcome.code, outcome.data["status"]), (OK, "approved"))
        row = store.get_lead(LEAD_ID)
        assert row is not None
        self.assertEqual(row["approved_at"], NOW)

        again = decide_lead(LEAD_ID, True, store, NOW)
        self.assertEqual(again.code, CONFLICT)
        self.assertIn("already approved", again.message)
        self.assertEqual(decide_lead(LEAD_ID, False, store, NOW).code, CONFLICT)  # no flip

    def test_reject_leaves_no_approved_at(self) -> None:
        store = memory_store([lead()])
        self.assertEqual(decide_lead(LEAD_ID, False, store, NOW).code, OK)
        row = store.get_lead(LEAD_ID)
        assert row is not None
        self.assertEqual((row["status"], row.get("approved_at")), ("rejected", None))

    def test_unknown_lead(self) -> None:
        self.assertEqual(decide_lead("nope", True, memory_store([]), NOW).code, NOT_FOUND)

    def test_lost_race_is_a_conflict(self) -> None:
        store = memory_store([lead()])
        store.set_status = lambda *_args: False  # someone else decided between read and update
        outcome = decide_lead(LEAD_ID, True, store, NOW)
        self.assertEqual(outcome.code, CONFLICT)
        self.assertIn("no longer pending", outcome.message)


class RecordRepliedTest(unittest.TestCase):
    def test_only_after_contact_and_once(self) -> None:
        self.assertEqual(record_replied(LEAD_ID, memory_store([lead()]), NOW).code, REFUSED)
        store = memory_store([lead(status="approved")])
        self.assertEqual(record_replied(LEAD_ID, store, NOW).code, OK)
        self.assertEqual(record_replied(LEAD_ID, store, NOW).code, CONFLICT)
        self.assertEqual(record_replied("nope", store, NOW).code, NOT_FOUND)


class DecideOutboxEmailTest(unittest.TestCase):
    def test_approve_once_logs_the_contact(self) -> None:
        store = memory_store([lead(status="approved")])
        outbox_id = with_follow_up(store)
        outcome = decide_outbox_email(outbox_id, True, store, NOW)
        self.assertEqual(outcome.code, OK)
        self.assertEqual(outcome.data["email"]["status"], "sent")
        row = store.get_lead(LEAD_ID)
        assert row is not None
        self.assertEqual(row["last_contacted_at"], NOW)

        again = decide_outbox_email(outbox_id, True, store, NOW)
        self.assertEqual(again.code, CONFLICT)
        self.assertIn("already sent", again.message)

    def test_no_send_after_reply_but_reject_works(self) -> None:
        store = memory_store([lead(status="approved")])
        outbox_id = with_follow_up(store)
        store.record_reply(LEAD_ID, NOW)
        refused = decide_outbox_email(outbox_id, True, store, NOW)
        self.assertEqual(refused.code, REFUSED)
        self.assertIn("replied", refused.message)
        self.assertEqual(decide_outbox_email(outbox_id, False, store, NOW).code, OK)

    def test_n8n_mode_approves_then_confirm_sends_once(self) -> None:
        store = memory_store([lead(status="approved")])
        outbox_id = with_follow_up(store)
        self.assertEqual(confirm_sent(outbox_id, "me@example.com", store, NOW).code, CONFLICT)  # not approved yet
        outcome = decide_outbox_email(outbox_id, True, store, NOW, approved_status="approved")
        self.assertEqual((outcome.code, outcome.data["email"]["status"]), (OK, "approved"))

        done = confirm_sent(outbox_id, "me@example.com", store, NOW)
        self.assertEqual((done.code, done.data["email"]["status"], done.data["email"]["sent_to"]),
                         (OK, "sent", "me@example.com"))
        again = confirm_sent(outbox_id, "me@example.com", store, NOW)
        self.assertEqual(again.code, CONFLICT)
        self.assertIn("is sent, not approved", again.message)
        self.assertEqual(confirm_sent("nope", "me@example.com", store, NOW).code, NOT_FOUND)

    def test_rejected_email_cant_be_confirmed(self) -> None:
        store = memory_store([lead(status="approved")])
        outbox_id = with_follow_up(store)
        decide_outbox_email(outbox_id, False, store, NOW)
        self.assertEqual(confirm_sent(outbox_id, "me@example.com", store, NOW).code, CONFLICT)

    def test_unknown_email(self) -> None:
        self.assertEqual(decide_outbox_email("nope", True, memory_store([]), NOW).code, NOT_FOUND)


if __name__ == "__main__":
    unittest.main()
