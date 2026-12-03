"""Saving leads to Supabase: db.py directly, and run_lead(save=True).

These talk to the real `leads` table (skipped if Supabase isn't set up in
.env) but never call the model: run_lead's research step is replaced with a
canned answer, so the tests are free and give the same result every time.
"""

from __future__ import annotations

import unittest
from typing import Any
from unittest import mock

import agent
from db import DbError, get_lead, save_lead, set_status
from tests.support import TEST_MARKER, delete_lead, make_record, supabase_configured

# What the model would submit for a cold lead: nothing met, nothing found.
# Cold means no draft model call either, so run_lead makes no API calls.
COLD_ASSESSMENT: dict[str, Any] = {
    "research": {"summary": "Nothing found.", "nothing_found": True, "findings": []},
    "criteria": {key: {"met": False, "reason": "test"} for key in agent.CRITERIA},
}
# What agent.assess (research + next-action decision) returns for that lead.
# Patching assess rather than research_loop: since v2, research_loop returns
# a Submission and is followed by the decision step.
COLD_RUN = (COLD_ASSESSMENT, "complete", {"action": "disqualify", "reason": "test", "question": ""})


@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class SaveLeadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.created: list[str] = []

    def tearDown(self) -> None:
        for lead_id in self.created:
            delete_lead(lead_id)
            self.assertIsNone(get_lead(lead_id), "test row was not cleaned up")

    def save(self, record: dict[str, Any]) -> str:
        lead_id = save_lead(record)
        self.created.append(lead_id)
        return lead_id

    def test_round_trip_and_defaults(self) -> None:
        lead_id = self.save(make_record())
        row = get_lead(lead_id)
        assert row is not None
        self.assertEqual(row["company"], make_record()["company"])
        self.assertEqual(row["research"]["findings"][0]["claim"], "A test claim")  # jsonb survives
        # Columns the database fills in, not the code:
        self.assertEqual(row["status"], "pending_approval")
        self.assertIsNone(row["approved_at"])
        self.assertTrue(row["created_at"])

    def test_extra_keys_are_not_stored(self) -> None:
        # SPEC: store only the form fields plus the research. A stray key
        # (here one that would set the status) must not reach the database.
        lead_id = self.save(make_record(status="approved", phone="555-0100"))
        row = get_lead(lead_id)
        assert row is not None
        self.assertEqual(row["status"], "pending_approval")
        self.assertNotIn("phone", row)

    def test_constraint_violation_raises(self) -> None:
        # tier has a check constraint in sql/leads.sql; db.py must raise,
        # not return quietly, because a lost lead is a real error.
        with self.assertRaises(DbError):
            self.save(make_record(tier="lukewarm"))

    def test_bad_ids_raise_before_any_query(self) -> None:
        with self.assertRaises(DbError):
            get_lead("not-a-uuid")
        with self.assertRaises(DbError):
            set_status("x&status=eq.approved", "approved")

    def test_unknown_id_returns_none(self) -> None:
        self.assertIsNone(get_lead("00000000-0000-0000-0000-000000000000"))

    def test_run_lead_saves_one_row_and_logs_once(self) -> None:
        form = {k: make_record()[k] for k in ("name", "email", "company", "website", "message")}
        with mock.patch.object(agent, "assess", return_value=COLD_RUN), \
                mock.patch.object(agent, "log_run") as log_run:
            result = agent.run_lead(form, save=True)
        self.created.append(result["lead_id"])

        log_run.assert_called_once()  # CLAUDE.md: exactly one log per run
        self.assertEqual(result["status"], "pending_approval")
        # A stale mock would make the run crash into the "error" path, which
        # also ends cold; this makes sure the run really completed.
        self.assertEqual(result["stopped_reason"], "complete")
        self.assertEqual(result["next_action"], "disqualify")
        row = get_lead(result["lead_id"])
        assert row is not None
        self.assertEqual((row["tier"], row["score"], row["draft_source"]), ("cold", 0, "template"))
        self.assertIn(TEST_MARKER, row["company"])

    def test_run_lead_dry_run_saves_nothing(self) -> None:
        form = {k: make_record()[k] for k in ("name", "email", "company", "website", "message")}
        with mock.patch.object(agent, "assess", return_value=COLD_RUN), \
                mock.patch.object(agent, "log_run") as log_run, \
                mock.patch.object(agent, "save_lead") as save:
            result = agent.run_lead(form, save=False)
        save.assert_not_called()
        log_run.assert_called_once()
        self.assertEqual(result["status"], "not_saved")
        self.assertEqual(result["stopped_reason"], "complete")

    def test_save_failure_propagates_and_is_logged(self) -> None:
        form = {k: make_record()[k] for k in ("name", "email", "company", "website", "message")}
        with mock.patch.object(agent, "assess", return_value=COLD_RUN), \
                mock.patch.object(agent, "log_run") as log_run, \
                mock.patch.object(agent, "save_lead", side_effect=DbError("simulated outage")):
            with self.assertRaises(DbError):
                agent.run_lead(form, save=True)
        log_run.assert_called_once()
        self.assertIn("Save failed", log_run.call_args.kwargs["output"])


class ValidationTest(unittest.TestCase):
    """No Supabase needed: bad input is rejected before anything else."""

    def test_invalid_lead_is_logged_without_model_call(self) -> None:
        with mock.patch.object(agent, "assess") as loop, \
                mock.patch.object(agent, "log_run") as log_run:
            result = agent.run_lead({**make_record(), "email": "nope"}, save=True)
        loop.assert_not_called()
        log_run.assert_called_once()
        self.assertIn("Invalid email", result["error"])


if __name__ == "__main__":
    unittest.main()
