"""approve.py against real throwaway rows in Supabase (skipped if not set up).

approve.main() takes an `ask` function, so these tests answer the y/N
question with a stub instead of a person typing.
"""

from __future__ import annotations

import contextlib
import io
import unittest
from typing import Callable

from approve import main
from db import get_lead, save_lead
from tests.support import delete_lead, make_record, supabase_configured


def answer(text: str) -> Callable[[str], str]:
    return lambda _prompt: text


def no_input(_prompt: str) -> str:
    raise EOFError  # what input() raises when there's no terminal


@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class ApproveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.lead_id = save_lead(make_record())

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

    def test_unknown_and_malformed_ids(self) -> None:
        code, out = self.run_approve(["00000000-0000-0000-0000-000000000000", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("No lead", out)
        code, out = self.run_approve(["x&status=eq.approved", "--yes"])
        self.assertEqual(code, 1)
        self.assertIn("Not a valid lead id", out)


if __name__ == "__main__":
    unittest.main()
