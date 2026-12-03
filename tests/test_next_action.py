"""v2 next action: what code allows, how the model's choice is checked, and
the research -> score -> decide conversation (including one research_more).

Offline and free: call_llm is replaced by a script of canned model replies,
so each test controls exactly what "the model" does and runs the same every
time. No Supabase, no web: web_search is stubbed too.
"""

from __future__ import annotations

import itertools
import json
import time
import unittest
from typing import Any
from unittest import mock

import agent
import drafting
from lead import validate_lead
from llm import LLMResponse, ToolCall

LEAD = validate_lead({
    "name": "Ana Lim", "email": "ana@example.com", "company": "Test Dental",
    "website": "https://test-dental-example.com", "message": "We miss patient calls after hours.",
})
_ids = itertools.count(1)


def criteria(met: set[str]) -> dict[str, Any]:
    return {key: {"met": key in met, "reason": "test"} for key in agent.CRITERIA}


HOT = criteria({"service_business", "mentions_pain", "size_2_50", "online_presence"})  # 85
WARM = criteria({"service_business", "mentions_pain"})  # 50
COLD = criteria(set())  # 0
NO_RESEARCH = {"summary": "Nothing found.", "nothing_found": True, "findings": []}


def submit(crit: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    return ("submit_assessment", {"research": NO_RESEARCH, "criteria": crit})


def choose(action: str, reason: str = "test reason", question: str = "") -> tuple[str, dict[str, Any]]:
    return ("choose_next_action", {"action": action, "reason": reason, "question": question})


def reply(*calls: tuple[str, dict[str, Any]]) -> LLMResponse:
    """A fake model turn that makes these tool calls."""
    tool_calls = [ToolCall(id=f"toolu_{next(_ids)}", name=name, input=inp) for name, inp in calls]
    return LLMResponse(
        text="", tool_calls=tool_calls, stop_reason="tool_use",
        input_tokens=100, output_tokens=20, cost_usd=0.0001, latency_ms=1, model="fake",
        assistant_message={"role": "assistant", "content": [
            {"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in tool_calls
        ]},
    )


class Script:
    """Stands in for call_llm: returns the next canned reply and records how
    it was called (tool_choice, the tools, the messages)."""

    def __init__(self, *replies: LLMResponse | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                 model: str = "", max_tokens: int = 0, tool_choice: str | None = None) -> LLMResponse:
        self.calls.append({
            "tool_choice": tool_choice,
            "tools": json.dumps(tools, sort_keys=True),
            # A copy: the agent keeps appending to the same list afterwards.
            "messages": list(messages),
        })
        if not self.replies:
            raise AssertionError("the agent made more model calls than the test scripted")
        nxt = self.replies.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def last_note(call: dict[str, Any]) -> str:
    """The text of the first tool result in the last message of a call: for a
    decision turn, the score note with the allowed actions."""
    return call["messages"][-1]["content"][0]["content"]


def new_state(**overrides: Any) -> agent.RunState:
    state = agent.RunState(lead=LEAD, nonce="testnonce", start=time.monotonic())
    for key, value in overrides.items():
        setattr(state, key, value)
    return state


def assert_well_formed(test: unittest.TestCase, messages: list[dict[str, Any]]) -> None:
    """Every tool call the model made gets a result in the very next message
    (except in the last turn, which the agent doesn't answer). The real API
    rejects a conversation that breaks this."""
    for i, msg in enumerate(messages):
        if msg["role"] != "assistant":
            continue
        ids = {b["id"] for b in msg["content"] if b["type"] == "tool_use"}
        if i == len(messages) - 1 or not ids:
            continue
        nxt = messages[i + 1]
        answered = {b["tool_use_id"] for b in nxt["content"]} if isinstance(nxt["content"], list) else set()
        test.assertEqual(ids, answered, f"tool calls in message {i} not all answered")


class AllowedActionsTest(unittest.TestCase):
    def test_tier_matrix(self) -> None:
        state = new_state(research_more_used=True)  # leave research_more out of this test
        self.assertEqual(agent.allowed_actions("hot", state), ["draft_reply", "ask_clarifying_question", "disqualify"])
        self.assertEqual(agent.allowed_actions("warm", state), ["draft_reply", "ask_clarifying_question", "disqualify"])
        # Decision 2: a cold lead never gets a full reply.
        self.assertEqual(agent.allowed_actions("cold", state), ["ask_clarifying_question", "disqualify"])

    def test_research_more_only_with_budget_and_time(self) -> None:
        self.assertIn("research_more", agent.allowed_actions("warm", new_state()))
        cases = {
            "already used": new_state(research_more_used=True),
            "budget spent": new_state(searches=agent.MAX_SEARCHES, fetches=agent.MAX_FETCHES),
            "too late": new_state(start=time.monotonic() - agent.RESEARCH_MORE_BEFORE_S),
            "no turns left": new_state(turns=agent.MAX_TURNS - 1),
        }
        for why, state in cases.items():
            self.assertNotIn("research_more", agent.allowed_actions("warm", state), why)

    def test_research_more_with_partial_budget(self) -> None:
        # Searches used up but a fetch left: another round still makes sense.
        self.assertIn("research_more", agent.allowed_actions("hot", new_state(searches=agent.MAX_SEARCHES)))


class CleanDecisionTest(unittest.TestCase):
    def test_valid_choice_kept(self) -> None:
        d = agent.clean_decision(
            {"action": "ask_clarifying_question", "reason": " vague ", "question": "What takes most time?"},
            ["ask_clarifying_question", "disqualify"], "cold",
        )
        self.assertEqual(d, {"action": "ask_clarifying_question", "reason": "vague", "question": "What takes most time?"})

    def test_disallowed_action_falls_back(self) -> None:
        # The schema hides draft_reply from a cold lead; if the model sends it
        # anyway, code doesn't accept it.
        d = agent.clean_decision({"action": "draft_reply", "reason": "x"}, ["ask_clarifying_question", "disqualify"], "cold")
        self.assertEqual(d["action"], "disqualify")
        self.assertTrue(d["reason"].startswith("fallback"))

    def test_missing_reason_falls_back(self) -> None:
        for reason in (None, "", "   ", 42):
            d = agent.clean_decision({"action": "disqualify", "reason": reason}, list(agent.FINAL_ACTIONS), "hot")
            self.assertEqual(d["action"], "draft_reply", reason)  # hot's fallback, as in v1

    def test_garbage_falls_back(self) -> None:
        for raw in (None, "draft_reply", [], {"action": "send_now", "reason": "x"}):
            self.assertTrue(agent.clean_decision(raw, list(agent.FINAL_ACTIONS), "warm")["reason"].startswith("fallback"))

    def test_long_text_is_capped(self) -> None:
        d = agent.clean_decision({"action": "disqualify", "reason": "r" * 5000, "question": "q" * 5000},
                                 list(agent.FINAL_ACTIONS), "hot")
        self.assertEqual((len(d["reason"]), len(d["question"])), (agent.MAX_REASON_CHARS, agent.MAX_QUESTION_CHARS))


class AssessTest(unittest.TestCase):
    """The whole research -> score -> decide conversation, with a scripted model."""

    def run_assess(self, script: Script, state: agent.RunState | None = None) -> tuple[Any, ...]:
        state = state or new_state()
        results = [{"title": "t", "url": "https://test-dental-example.com/about", "snippet": "s"}]
        with mock.patch.object(agent, "call_llm", script), \
                mock.patch.object(agent, "web_search", return_value=results):
            assessment, stopped, decision = agent.assess(state)
        if script.calls:
            assert_well_formed(self, script.calls[-1]["messages"])
        return assessment, stopped, decision, state

    def test_submit_then_choose(self) -> None:
        script = Script(reply(submit(HOT)), reply(choose("draft_reply", "clear pain, good fit")))
        assessment, stopped, decision, _ = self.run_assess(script)
        self.assertEqual((stopped, decision["action"], decision["reason"]), ("complete", "draft_reply", "clear pain, good fit"))
        self.assertEqual(assessment["criteria"], HOT)
        # The decision turn is forced, and the model was told the code's score.
        decide = script.calls[1]
        self.assertEqual(decide["tool_choice"], "choose_next_action")
        score_note = last_note(decide)
        self.assertIn("Score 85/100 (hot)", score_note)
        self.assertIn("Allowed actions now: draft_reply, ask_clarifying_question, disqualify, research_more", score_note)

    def test_cold_lead_is_not_offered_draft_reply(self) -> None:
        script = Script(reply(submit(COLD)), reply(choose("disqualify", "job seeker")))
        _, _, decision, _ = self.run_assess(script)
        self.assertIn("Allowed actions now: ask_clarifying_question, disqualify, research_more.", last_note(script.calls[1]))
        self.assertEqual(decision["action"], "disqualify")

    def test_disallowed_choice_gets_one_retry(self) -> None:
        script = Script(
            reply(submit(COLD)),
            reply(choose("draft_reply")),
            reply(choose("ask_clarifying_question", "vague but could fit", "What first?")),
        )
        _, _, decision, _ = self.run_assess(script)
        self.assertEqual(decision["action"], "ask_clarifying_question")
        retry_note = script.calls[2]["messages"][-1]["content"][0]
        self.assertTrue(retry_note["is_error"])
        self.assertIn("Choose one of: ask_clarifying_question, disqualify", retry_note["content"])

    def test_cold_lead_insisting_on_draft_reply_is_overruled(self) -> None:
        script = Script(reply(submit(COLD)), reply(choose("draft_reply")), reply(choose("draft_reply")))
        _, _, decision, _ = self.run_assess(script)
        self.assertEqual(decision["action"], "disqualify")
        self.assertIn("not allowed", decision["reason"])
        self.assertEqual(len(script.calls), 3)  # one retry, no more

    def test_tools_never_change_within_the_conversation(self) -> None:
        # Regression (eval round v2-1): changing a tool definition mid-
        # conversation makes the API reject the model's earlier thinking
        # blocks with a 400. Every call must send identical tools.
        script = Script(
            reply(submit(WARM)),
            reply(choose("research_more", "need the team size")),
            reply(("web_search", {"query": "team"})),
            reply(submit(COLD)),
            reply(choose("draft_reply")),
            reply(choose("disqualify", "not a buyer")),
        )
        self.run_assess(script)
        self.assertEqual(len({c["tools"] for c in script.calls}), 1)

    def test_research_more_round(self) -> None:
        script = Script(
            reply(submit(WARM)),
            reply(choose("research_more", "need the team size")),
            reply(("web_search", {"query": "Test Dental team"})),
            reply(submit(HOT)),
            reply(choose("draft_reply", "now clearly a fit")),
        )
        assessment, stopped, decision, state = self.run_assess(script)
        self.assertTrue(state.research_more_used)
        self.assertEqual(state.searches, 1)
        self.assertEqual(assessment["criteria"], HOT)  # the second assessment counts
        self.assertEqual((stopped, decision["action"]), ("complete", "draft_reply"))
        self.assertIn("research_more", last_note(script.calls[1]))
        self.assertNotIn("research_more", last_note(script.calls[4]))  # only once
        # The re-score after more research reached the model.
        self.assertIn("Score 85/100 (hot)", last_note(script.calls[4]))

    def test_research_more_without_new_submit_keeps_first_assessment(self) -> None:
        # After research_more the model keeps searching and never submits
        # again before the turn limit: the first assessment stands and the
        # decision falls back. Start 3 turns from the limit: 1 for the first
        # submit, which leaves exactly the 2 research_more needs, both spent
        # on searches.
        state = new_state(turns=agent.MAX_TURNS - 3)
        script = Script(
            reply(submit(WARM)),
            reply(choose("research_more", "need more")),
            reply(("web_search", {"query": "q1"})),
            reply(("web_search", {"query": "q2"})),
        )
        assessment, stopped, decision, _ = self.run_assess(script, state)
        self.assertEqual(stopped, "tool_limit")
        self.assertEqual(assessment["criteria"], WARM)
        self.assertEqual(decision["action"], "draft_reply")  # warm's fallback
        self.assertIn("no new assessment", decision["reason"])

    def test_choose_during_research_is_refused(self) -> None:
        script = Script(
            reply(choose("draft_reply")),  # too early: no score yet
            reply(submit(WARM)),
            reply(choose("ask_clarifying_question", "vague", "What would you automate first?")),
        )
        _, _, decision, state = self.run_assess(script)
        self.assertEqual(decision["action"], "ask_clarifying_question")
        refusal = script.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(refusal["is_error"])
        self.assertIn("submit_assessment first", refusal["content"])
        self.assertEqual(state.tool_calls, 0)  # control tools don't use the budget

    def test_submit_with_parallel_call_gets_both_results(self) -> None:
        script = Script(
            reply(("web_search", {"query": "x"}), submit(WARM)),
            reply(choose("draft_reply")),
        )
        _, _, decision, state = self.run_assess(script)
        self.assertEqual(decision["action"], "draft_reply")
        self.assertEqual(state.searches, 0)  # the search in the submit turn didn't run

    def test_decide_call_failure_falls_back(self) -> None:
        script = Script(reply(submit(HOT)), RuntimeError("API down"))
        _, stopped, decision, _ = self.run_assess(script)
        self.assertEqual((stopped, decision["action"]), ("complete", "draft_reply"))
        self.assertIn("model call failed", decision["reason"])

    def test_no_submit_means_fallback(self) -> None:
        # Out of time before any submit: like v1, nothing assessed -> cold.
        state = new_state(start=time.monotonic() - agent.HARD_DEADLINE_S)
        assessment, stopped, decision, _ = self.run_assess(Script(), state)
        self.assertEqual((assessment, stopped, decision["action"]), ({}, "time_limit", "disqualify"))


class RunLeadDraftTest(unittest.TestCase):
    """Which email each decision produces (assess is stubbed)."""

    def run_with(self, crit: dict[str, Any], decision: dict[str, str]) -> dict[str, Any]:
        assessment = {"research": NO_RESEARCH, "criteria": crit}
        with mock.patch.object(agent, "assess", return_value=(assessment, "complete", decision)), \
                mock.patch.object(agent, "log_run") as log_run:
            result = agent.run_lead(LEAD.to_dict(), save=False)
        log_run.assert_called_once()
        return result

    def test_disqualify_hot_lead_gets_cold_template_without_model(self) -> None:
        with mock.patch.object(agent, "draft_email") as de, mock.patch.object(agent, "draft_question") as dq:
            result = self.run_with(HOT, {"action": "disqualify", "reason": "vendor pitch", "question": ""})
        de.assert_not_called()
        dq.assert_not_called()
        self.assertEqual((result["tier"], result["next_action"], result["draft_source"]), ("hot", "disqualify", "template"))
        self.assertEqual(result["next_action_reason"], "vendor pitch")

    def test_ask_uses_draft_question_with_suggestion(self) -> None:
        fake = drafting.Draft(subject="Q", body="What would you automate?", source="model")
        with mock.patch.object(agent, "draft_question", return_value=fake) as dq:
            result = self.run_with(COLD, {"action": "ask_clarifying_question", "reason": "vague", "question": "What first?"})
        self.assertEqual(dq.call_args.args[2], "What first?")
        self.assertEqual((result["next_action"], result["draft_body"]), ("ask_clarifying_question", "What would you automate?"))

    def test_ask_without_time_uses_clarify_template(self) -> None:
        with mock.patch.object(agent, "HARD_DEADLINE_S", 0), mock.patch.object(agent, "draft_question") as dq:
            result = self.run_with(WARM, {"action": "ask_clarifying_question", "reason": "vague", "question": ""})
        dq.assert_not_called()
        self.assertEqual(result["draft_subject"], drafting.clarify_template(LEAD).subject)

    def test_draft_reply_for_cold_is_overruled(self) -> None:
        # assess never returns this, but run_lead double-checks anyway.
        with mock.patch.object(agent, "draft_email") as de:
            result = self.run_with(COLD, {"action": "draft_reply", "reason": "x", "question": ""})
        de.assert_not_called()
        self.assertEqual((result["next_action"], result["draft_source"]), ("disqualify", "template"))

    def test_result_reports_budget_use(self) -> None:
        result = self.run_with(COLD, {"action": "disqualify", "reason": "x", "question": ""})
        for key in ("searches", "fetches", "research_more_used", "next_action", "next_action_reason"):
            self.assertIn(key, result)


class DraftQuestionTest(unittest.TestCase):
    """drafting.draft_question with a scripted model."""

    def draft(self, *replies: LLMResponse) -> drafting.Draft:
        with mock.patch.object(drafting, "call_llm", Script(*replies)):
            return drafting.draft_question(LEAD, {"findings": []}, "How do you book today?")

    def write(self, body: str) -> LLMResponse:
        return reply(("write_draft", {"subject": "A question", "body": body, "uses_finding": -1}))

    def test_good_question_is_kept(self) -> None:
        d = self.draft(
            self.write("Hi Ana, thanks for writing. How do you handle after-hours calls today?"),
            reply(("review_draft", {"issues": [], "revised": False})),  # v2 self-review
        )
        self.assertEqual(d.source, "model")
        self.assertEqual(d.self_review, {"issues": [], "revised": False, "kept": "original"})
        self.assertIn("?", d.body)

    def test_no_question_mark_is_retried_then_template(self) -> None:
        d = self.draft(self.write("Hi Ana, thanks."), self.write("Hi Ana, thanks again."))
        self.assertEqual(d.source, "template")
        self.assertEqual(d.subject, drafting.clarify_template(LEAD).subject)
        self.assertIn("must ask the lead a question", d.rejections[0])

    def test_question_rules_include_the_shared_rules(self) -> None:
        # One copy of the rules: a change to COMMON_RULES reaches both prompts.
        for prompt in (drafting.DRAFT_SYSTEM, drafting.QUESTION_SYSTEM):
            self.assertIn(drafting.COMMON_RULES, prompt)

    def test_question_with_link_is_rejected(self) -> None:
        problems = drafting.check_question({"subject": "s", "body": "See https://x.com?", "uses_finding": -1}, 0)
        self.assertIn("contains a link", problems)


if __name__ == "__main__":
    unittest.main()
