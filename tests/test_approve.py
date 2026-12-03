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
import unittest
from typing import Any, Callable
from unittest import mock

import approve
from approve import main
from db import get_lead, save_lead
from tests.support import delete_lead, make_record, supabase_configured


def answer(text: str) -> Callable[[str], str]:
    return lambda _prompt: text


def no_input(_prompt: str) -> str:
    raise EOFError  # what input() raises when there's no terminal


@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class ApproveTest(unittest.TestCase):
    POST_APPROVAL_OK: dict[str, Any] = {
        "outbox_new": True, "to_email": "test@example.com", "follow_up_at": "2026-12-07T12:00:00+00:00",
        "follow_up_days": 3, "defaults_used": [], "already_done": False,
    }

    def setUp(self) -> None:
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
        self.post_approval.assert_called_once_with(self.lead_id)
        self.assertIn("recorded as sent", out)
        self.assertIn("Follow-up check: 2026-12-07 (3 days)", out)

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


if __name__ == "__main__":
    unittest.main()
