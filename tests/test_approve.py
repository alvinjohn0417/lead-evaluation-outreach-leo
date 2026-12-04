"""approve.py against real throwaway rows in Supabase (skipped if not set up).

approve.main() takes an `ask` function, so these tests answer the y/N
question with a stub instead of a person typing.

v2: approving also runs the post-approval step (outreach.py). Here it's
replaced by a stub, so approving costs nothing and these tests stay about
approve.py itself; tests/test_outreach.py tests the step.
"""

from __future__ import annotations

import contextlib
import io
import os
import unittest
from typing import Any, Callable
from unittest import mock

import approve
from approve import main
from db import get_lead, get_outbox, insert_outbox, save_lead, set_status
from tests.support import delete_lead, make_record, supabase_configured


def answer(text: str) -> Callable[[str], str]:
    return lambda _prompt: text


def no_input(_prompt: str) -> str:
    raise EOFError  # what input() raises when there's no terminal


SIMULATE = {"SEND_MODE": "simulate", "TEST_RECIPIENT": "", "LEO_ALLOW_REAL_SEND": ""}
N8N_TEST = {"SEND_MODE": "n8n", "TEST_RECIPIENT": "me@example.com", "LEO_ALLOW_REAL_SEND": ""}
N8N_UNSAFE = {"SEND_MODE": "n8n", "TEST_RECIPIENT": "", "LEO_ALLOW_REAL_SEND": ""}


def pin_send_settings(test: unittest.TestCase, values: dict[str, str]) -> None:
    """The tests choose the send settings, whatever is in .env."""
    patcher = mock.patch.dict(os.environ, values)
    patcher.start()
    test.addCleanup(patcher.stop)


@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class ApproveTest(unittest.TestCase):
    POST_APPROVAL_OK: dict[str, Any] = {
        "outbox_new": True, "to_email": "test@example.com", "follow_up_at": "2026-12-07T12:00:00+00:00",
        "follow_up_days": 3, "defaults_used": [], "already_done": False,
    }

    def setUp(self) -> None:
        pin_send_settings(self, SIMULATE)
        self.lead_id = save_lead(make_record())
        patcher = mock.patch.object(approve, "run_post_approval", return_value=self.POST_APPROVAL_OK)
        self.post_approval = patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        delete_lead(self.lead_id)

    def run_approve(self, argv: list[str], ask: Callable[[str], str] = no_input) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):  # keep the test output tidy
            code = main(argv, ask=ask)
        return code, out.getvalue()

    def status(self) -> tuple[str, bool]:
        row = get_lead(self.lead_id)
        assert row is not None
        return row["status"], row["approved_at"] is not None

    def test_shows_the_draft(self) -> None:
        _code, out = self.run_approve([self.lead_id], ask=answer("n"))
        for text in ("Test Person", "Score:", "A test claim", "Subject: Test subject", "Test body"):
            self.assertIn(text, out)

    def test_anything_but_yes_changes_nothing(self) -> None:
        for ask in (answer("n"), answer(""), answer("maybe"), no_input):
            code, out = self.run_approve([self.lead_id], ask=ask)
            self.assertEqual(code, 0)
            self.assertIn("Nothing changed", out)
        self.assertEqual(self.status(), ("pending_approval", False))

    def test_approve_then_refuse_any_further_change(self) -> None:
        code, _ = self.run_approve([self.lead_id], ask=answer("Y"))
        self.assertEqual(code, 0)
        self.assertEqual(self.status(), ("approved", True))

        for argv in ([self.lead_id, "--yes"], [self.lead_id, "--reject", "--yes"]):
            code, out = self.run_approve(argv)
            self.assertEqual(code, 1)
            self.assertIn("already approved", out)
        self.assertEqual(self.status(), ("approved", True))

    def test_reject_then_refuse_approval(self) -> None:
        code, _ = self.run_approve([self.lead_id, "--reject"], ask=answer("yes"))
        self.assertEqual(code, 0)
        self.assertEqual(self.status(), ("rejected", False))  # no approved_at on a rejection

        code, out = self.run_approve([self.lead_id, "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("already rejected", out)

    def test_approval_runs_the_post_approval_step(self) -> None:
        code, out = self.run_approve([self.lead_id, "--yes"])
        self.assertEqual(code, 0)
        self.post_approval.assert_called_once_with(self.lead_id, outbox_status="sent")
        self.assertIn("recorded as sent", out)
        self.assertIn("Follow-up check: 2026-12-07 (3 days)", out)

    def test_n8n_mode_leaves_the_email_for_n8n(self) -> None:
        pin_send_settings(self, N8N_TEST)
        self.post_approval.return_value = {**self.POST_APPROVAL_OK, "outbox_status": "approved"}
        code, out = self.run_approve([self.lead_id, "--yes"])
        self.assertEqual(code, 0, out)
        self.post_approval.assert_called_once_with(self.lead_id, outbox_status="approved")
        self.assertIn("waits for n8n", out)

    def test_unsafe_send_settings_refuse_approval_but_not_rejection(self) -> None:
        pin_send_settings(self, N8N_UNSAFE)
        code, out = self.run_approve([self.lead_id, "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("LEO_ALLOW_REAL_SEND", out)
        self.assertEqual(self.status(), ("pending_approval", False))  # refused before any change
        code, _ = self.run_approve([self.lead_id, "--reject", "--yes"])
        self.assertEqual(code, 0)
        self.post_approval.assert_not_called()

    def test_no_post_approval_without_approval(self) -> None:
        self.run_approve([self.lead_id, "--reject", "--yes"])
        self.run_approve([self.lead_id], ask=answer("n"))
        self.post_approval.assert_not_called()

    def test_post_approval_failure_keeps_the_approval(self) -> None:
        self.post_approval.return_value = {"error": "DbError: simulated outage"}
        code, out = self.run_approve([self.lead_id, "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("simulated outage", out)
        self.assertIn(f"py outreach.py {self.lead_id}", out)
        self.assertEqual(self.status(), ("approved", True))  # the human's decision stands

    def test_unknown_and_malformed_ids(self) -> None:
        code, out = self.run_approve(["00000000-0000-0000-0000-000000000000", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("No lead", out)
        code, out = self.run_approve(["x&status=eq.approved", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("Not a valid lead id", out)

    def test_replied(self) -> None:
        code, out = self.run_approve([self.lead_id, "--replied"])
        self.assertEqual(code, 1)  # still pending: we never emailed them
        self.assertIn("only an approved or closed lead", out)

        self.run_approve([self.lead_id, "--yes"])
        code, out = self.run_approve([self.lead_id, "--replied"])
        self.assertEqual(code, 0, out)
        row = get_lead(self.lead_id)
        assert row is not None
        self.assertIsNotNone(row["replied_at"])
        self.assertIsNone(row["follow_up_at"])

        code, out = self.run_approve([self.lead_id, "--replied"])
        self.assertEqual(code, 1)
        self.assertIn("already recorded", out)

    def test_bad_argument_combinations(self) -> None:
        for argv in ([], [self.lead_id, "--outbox", self.lead_id], [self.lead_id, "--replied", "--reject"]):
            with self.assertRaises(SystemExit) as raised, contextlib.redirect_stderr(io.StringIO()):
                self.run_approve(argv)
            self.assertEqual(raised.exception.code, 2)


@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class ApproveOutboxTest(unittest.TestCase):
    """py approve.py --outbox <id>: a human decides on a follow-up email."""

    def setUp(self) -> None:
        pin_send_settings(self, SIMULATE)
        self.lead_id = save_lead(make_record(next_action="draft_reply", tier="hot", score=85))
        self.addCleanup(delete_lead, self.lead_id)
        set_status(self.lead_id, "approved", "2026-12-04T12:00:00+00:00")
        email_id = insert_outbox({
            "lead_id": self.lead_id, "sequence": 1, "to_email": "test@example.com",
            "subject": "Checking in", "body": "Hi Test, just checking in. Still a problem?",
            "status": "pending_approval",
        })
        assert email_id is not None
        self.email_id = email_id

    def run_approve(self, argv: list[str], ask: Callable[[str], str] = no_input) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(argv, ask=ask)
        return code, out.getvalue()

    def email(self) -> dict[str, Any]:
        row = get_outbox(self.email_id)
        assert row is not None
        return row

    def test_shows_it_and_no_means_no(self) -> None:
        code, out = self.run_approve(["--outbox", self.email_id], ask=answer(""))
        self.assertEqual(code, 0)
        for text in ("Follow-up #1", "Subject: Checking in", "just checking in", "Nothing changed"):
            self.assertIn(text, out)
        self.assertEqual(self.email()["status"], "pending_approval")

    def test_approve_marks_sent_once(self) -> None:
        code, out = self.run_approve(["--outbox", self.email_id], ask=answer("y"))
        self.assertEqual(code, 0, out)
        row = self.email()
        self.assertEqual(row["status"], "sent")
        self.assertIsNotNone(row["sent_at"])
        self.assertIsNotNone(row["approved_at"])
        lead = get_lead(self.lead_id)
        assert lead is not None
        self.assertIsNotNone(lead["last_contacted_at"])

        for argv in (["--outbox", self.email_id, "--yes"], ["--outbox", self.email_id, "--reject", "--yes"]):
            code, out = self.run_approve(argv)
            self.assertEqual(code, 1)
            self.assertIn("already sent", out)

    def test_n8n_mode_marks_approved_not_sent(self) -> None:
        pin_send_settings(self, N8N_TEST)
        code, out = self.run_approve(["--outbox", self.email_id, "--yes"])
        self.assertEqual(code, 0, out)
        row = self.email()
        self.assertEqual(row["status"], "approved")
        self.assertIsNotNone(row["approved_at"])
        self.assertIsNone(row["sent_at"])  # only n8n's confirmation sets it
        self.assertIn("once n8n confirms", out)

    def test_reject(self) -> None:
        code, _ = self.run_approve(["--outbox", self.email_id, "--reject", "--yes"])
        self.assertEqual(code, 0)
        self.assertEqual((self.email()["status"], self.email()["sent_at"]), ("rejected", None))

    def test_no_send_after_a_reply(self) -> None:
        self.run_approve([self.lead_id, "--replied"])
        code, out = self.run_approve(["--outbox", self.email_id, "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("lead replied", out)
        self.assertEqual(self.email()["status"], "pending_approval")
        code, _ = self.run_approve(["--outbox", self.email_id, "--reject", "--yes"])  # rejecting still works
        self.assertEqual(code, 0)

    def test_unknown_and_malformed_outbox_ids(self) -> None:
        code, out = self.run_approve(["--outbox", "00000000-0000-0000-0000-000000000000", "--yes"])
        self.assertEqual((code, "No outbox email" in out), (1, True))
        code, out = self.run_approve(["--outbox", "x&status=eq.sent", "--yes"])
        self.assertEqual((code, "Not a valid outbox id" in out), (1, True))


if __name__ == "__main__":
    unittest.main()
