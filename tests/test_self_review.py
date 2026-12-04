"""v2 self-review: the model critiques its own draft and may revise it once;
code checks still have the last word.

Offline and free: the model is the scripted fake from test_next_action.
"""

from __future__ import annotations

import time
import unittest
from typing import Any
from unittest import mock

import agent
import drafting
from llm import LLMResponse
from tests.test_next_action import LEAD, Script, reply

FINDINGS = [{"claim": "Open six days a week with three dentists.", "source_url": "https://test-dental-example.com"}]
GOOD_BODY = ("Hi Ana, I saw that your clinic is open six days a week with three dentists. "
             "Missed calls after hours are a common gap, and an automated follow-up can catch them. "
             "Would a short call this week work to talk it through?")


def write(body: str = GOOD_BODY, uses: int = 0, subject: str = "After-hours calls") -> LLMResponse:
    return reply(("write_draft", {"subject": subject, "body": body, "uses_finding": uses}))


def review(issues: list[str], revised: bool, **revision: Any) -> LLMResponse:
    return reply(("review_draft", {"issues": issues, "revised": revised, **revision}))


class SelfReviewTest(unittest.TestCase):
    def draft(self, *replies: LLMResponse | Exception, review_until: float | None = None,
              question: bool = False) -> tuple[drafting.Draft, Script]:
        script = Script(*replies)
        with mock.patch.object(drafting, "call_llm", script):
            if question:
                d = drafting.draft_question(LEAD, {"findings": FINDINGS}, review_until=review_until)
            else:
                d = drafting.draft_email(LEAD, {"findings": FINDINGS}, review_until=review_until)
        return d, script

    def test_clean_draft_is_kept(self) -> None:
        d, script = self.draft(write(), review([], False))
        self.assertEqual(len(script.calls), 2)
        self.assertEqual(script.calls[1]["tool_choice"], "review_draft")
        self.assertEqual(d.self_review, {"issues": [], "revised": False, "kept": "original"})
        self.assertTrue(d.body.startswith(GOOD_BODY))
        self.assertAlmostEqual(d.cost_usd, 0.0002)  # both calls counted

    def test_revision_replaces_the_draft(self) -> None:
        better = GOOD_BODY.replace("a common gap", "the gap you mentioned")
        d, _ = self.draft(write(), review(["not specific to their message"], True,
                                          subject="Your after-hours calls", body=better, uses_finding=0))
        self.assertEqual(d.self_review["kept"], "revision")
        self.assertEqual(d.self_review["issues"], ["not specific to their message"])
        self.assertEqual(d.subject, "Your after-hours calls")
        self.assertTrue(d.body.startswith(better))
        self.assertEqual(d.source, "model")

    def test_revision_that_breaks_a_code_rule_is_rejected(self) -> None:
        d, _ = self.draft(write(), review(["too short"], True, subject="s",
                                          body=GOOD_BODY + " Book at https://cal.example.com", uses_finding=0))
        self.assertEqual(d.self_review["kept"], "original")
        self.assertIn("contains a link", d.self_review["revision_rejected"])
        self.assertTrue(d.body.startswith(GOOD_BODY))  # the checked original stands

    def test_revision_with_bad_finding_number_is_rejected(self) -> None:
        d, _ = self.draft(write(), review(["x"], True, subject="s", body=GOOD_BODY, uses_finding=5))
        self.assertEqual(d.self_review["kept"], "original")
        self.assertIn("uses_finding", d.self_review["revision_rejected"])

    def test_revised_without_a_body_keeps_original(self) -> None:
        d, _ = self.draft(write(), review(["x"], True))
        self.assertEqual(d.self_review["kept"], "original")
        self.assertIn("missing", d.self_review["revision_rejected"])

    def test_review_failure_keeps_original(self) -> None:
        d, _ = self.draft(write(), RuntimeError("API down"))
        self.assertEqual(d.source, "model")
        self.assertTrue(d.body.startswith(GOOD_BODY))
        self.assertIn("API down", d.self_review["skipped"])

    def test_skipped_when_short_on_time(self) -> None:
        d, script = self.draft(write(), review_until=time.monotonic() - 1)
        self.assertEqual(len(script.calls), 1)  # no review call at all
        self.assertEqual(d.self_review, {"skipped": "time"})

    def test_failed_draft_gets_no_review(self) -> None:
        # Both attempts fail the code checks: the template goes out, and a
        # fixed template has nothing to review.
        d, script = self.draft(write(body="see https://x.com"), write(body="see https://x.com"))
        self.assertEqual(len(script.calls), 2)
        self.assertEqual(d.source, "template")
        self.assertIsNone(d.self_review)

    def test_draft_retried_by_code_is_reviewed_once(self) -> None:
        d, script = self.draft(write(body="see https://x.com"), write(), review([], False))
        self.assertEqual(len(script.calls), 3)
        self.assertEqual(d.self_review["kept"], "original")

    def test_reviewer_sees_the_same_rules_and_a_fenced_draft(self) -> None:
        _, script = self.draft(write(), review([], False))
        system = script.calls[1]["messages"][0]["content"]
        request = script.calls[1]["messages"][1]["content"]
        self.assertIn("End by suggesting a short call.", system)  # REPLY_RULES
        self.assertIn("Never mention budgets, prices, costs", system)  # COMMON_RULES
        self.assertNotIn("{", system.split("Rules the draft must follow:")[1].split("<untrusted")[0])  # all filled in
        self.assertIn('source="draft"', request)
        self.assertIn("Review it and call review_draft.", request)
        self.assertNotIn("Write the reply", request)

    def test_question_review_uses_question_rules(self) -> None:
        q = "Hi Ana, thanks for writing about your clinic. How do you follow up on after-hours calls today?"
        d, script = self.draft(
            reply(("write_draft", {"subject": "A question", "body": q, "uses_finding": 0})),
            review(["no question"], True, subject="A question", body="Hi Ana, thanks.", uses_finding=0),
            question=True,
        )
        self.assertIn("Ask exactly one clear question", script.calls[1]["messages"][0]["content"])
        # The revision dropped the question: check_question rejects it.
        self.assertIn("must ask the lead a question", d.self_review["revision_rejected"])
        self.assertTrue(d.body.startswith(q))

    def test_minus_one_with_findings_says_what_to_do(self) -> None:
        problems = drafting.check_draft({"subject": "s", "body": "b", "uses_finding": -1}, 3)
        self.assertEqual(len(problems), 1)
        self.assertIn("mention one of them in the body and set uses_finding to its number (0-2)", problems[0])

    def test_issue_list_is_capped(self) -> None:
        d, _ = self.draft(write(), review(["x" * 1000] * 50, False))
        self.assertEqual(len(d.self_review["issues"]), drafting.MAX_ISSUES)
        self.assertEqual(len(d.self_review["issues"][0]), drafting.MAX_ISSUE_CHARS)


class AgentSelfReviewTest(unittest.TestCase):
    """agent.make_draft passes the deadline and records the review."""

    def test_review_until_and_result(self) -> None:
        reviewed = drafting.Draft(subject="s", body="b", source="model",
                                  self_review={"issues": ["x"], "revised": True, "kept": "revision"})
        assessment = {"research": {"summary": "", "nothing_found": True, "findings": []},
                      "criteria": {k: {"met": True, "reason": "t"} for k in agent.CRITERIA}}
        decision = {"action": "draft_reply", "reason": "fit", "question": ""}
        with mock.patch.object(agent, "assess", return_value=(assessment, "complete", decision)), \
                mock.patch.object(agent, "draft_email", return_value=reviewed) as de, \
                mock.patch.object(agent, "log_run") as log_run:
            start = time.monotonic()
            result = agent.run_lead(LEAD.to_dict(), save=False)
        until = de.call_args.kwargs["review_until"]
        # About start + 60 - 8 (run_lead takes its own start a moment later).
        self.assertAlmostEqual(until, start + agent.HARD_DEADLINE_S - agent.REVIEW_RESERVE_S, delta=1)
        self.assertEqual(result["self_review"], reviewed.self_review)
        logged = [t for t in log_run.call_args.kwargs["tool_calls"] if t["name"] == "self_review"]
        self.assertEqual(len(logged), 1)

    def test_template_has_no_review(self) -> None:
        assessment = {"research": {"summary": "", "nothing_found": True, "findings": []}, "criteria": {}}
        decision = {"action": "disqualify", "reason": "x", "question": ""}
        with mock.patch.object(agent, "assess", return_value=(assessment, "complete", decision)), \
                mock.patch.object(agent, "log_run"):
            result = agent.run_lead(LEAD.to_dict(), save=False)
        self.assertIsNone(result["self_review"])


if __name__ == "__main__":
    unittest.main()
