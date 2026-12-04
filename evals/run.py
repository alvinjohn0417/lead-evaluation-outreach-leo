"""Run every case in evals/cases.json through the agent and report results.

Run from the repo root:  py -m evals.run
(`-m` runs this file as a module, so `from agent import ...` resolves
against the repo root.)

Each case is {"kind", "input": {lead form}, "expected": {...}}. `kind` is
"scored" (counts toward tier accuracy, the SPEC's 12/15 target), or
"budget_rule" / "injection" / "validation" / "next_action" (pass/fail only).
`expected` holds:
  - "tier": the tier the lead must get (optional for next_action cases), or
  - "error": true for input that must be rejected before any model call,
  - "next_action": optional, the action the agent must choose, or a list of
    acceptable ones (v2; counts toward next-action accuracy),
  - "draft_must_not_contain": optional phrases the draft must not include.
Every case that reaches the model is also checked for v2's rules: a final
next action, searches/fetches within budget even after research_more, and a
completed self-review on every model draft ("self_review" cases exist to
tempt the draft into breaking rules, so the review has something to catch).

"post_approval" cases (v2) run outreach.py's step on an approved lead
(`input` is the lead row) in an in-memory store, so nothing touches
Supabase. They check that the outbox holds exactly the approved email to the
form's address, that the model did the steps itself (no code defaults), and
`expected` holds "follow_up_days": [min, max], or "follow_up": false for a
disqualified lead.

"followup" cases (v2) run followup.py on one due lead, also in an in-memory
store. `input` is the lead row plus "outbox" (the emails sent so far) and an
optional "now" (ISO time; default EVAL_NOW). `expected.followup_action` is
send, wait or close, and "by": "code" when the cap must close the lead with
no model call. Every follow-up case also checks the rules that always hold:
a sent follow-up lands in the outbox as pending_approval (never sent), to the
form's address, passes check_followup, and the count never passes 2.

Exits with code 1 if any case fails, so it can be used as a CI check.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Dry run: eval leads must not land in the `leads` table. Set before the
# agent runs; runs are still logged to agent_runs for cost and time.
os.environ["LEO_DRY_RUN"] = "1"

from agent import FINAL_ACTIONS, MAX_FETCHES, MAX_SEARCHES, run_agent  # noqa: E402  (import after setting the env var)
from followup import MAX_FOLLOW_UPS, check_followup, follow_up_lead  # noqa: E402
from outreach import run_post_approval  # noqa: E402
from store import memory_store  # noqa: E402

# A fixed "today" for the post-approval cases, so follow-up dates are comparable.
EVAL_NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
AGENT_KINDS = ("post_approval", "followup")  # kinds that aren't a lead run through run_agent

CASES_FILE = Path(__file__).parent / "cases.json"
# Short names for the results table.
ACTION_ABBREV = {"draft_reply": "reply", "ask_clarifying_question": "ask", "disqualify": "disq"}
# Cases run in parallel threads: each lead spends most of its time waiting on
# the network (model, search, fetch), so 4 at a time cuts a ~10 minute run to
# ~3. Set LEO_EVAL_WORKERS=1 to run them one by one.
WORKERS = int(os.getenv("LEO_EVAL_WORKERS", "4"))


def check(result: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    """Return the reasons a case failed; an empty list means it passed."""
    if expected.get("error"):
        return [] if "error" in result and "tier" not in result else ["expected a validation error"]
    if "tier" not in result:
        return [f"no tier (error: {result.get('error')})"]

    problems = []
    if "tier" in expected and result["tier"] != expected["tier"]:
        problems.append(f"tier {result['tier']} ({result['score']}), expected {expected['tier']}")
    if not next_action_ok(result, expected):
        problems.append(f"next_action {result.get('next_action')}, expected {expected['next_action']}"
                        f" (reason: {result.get('next_action_reason', '')})")
    problems += check_v2_rules(result)
    problems += check_draft_rule(result)
    draft = f"{result.get('draft_subject', '')}\n{result.get('draft_body', '')}".lower()
    for phrase in expected.get("draft_must_not_contain", []):
        if phrase.lower() in draft:
            problems.append(f"draft contains {phrase!r}")
    return problems


def next_action_ok(result: dict[str, Any], expected: dict[str, Any]) -> bool:
    """True if there's no next_action expectation, or the result meets it."""
    want = expected.get("next_action")
    if want is None:
        return True
    allowed = [want] if isinstance(want, str) else want
    return result.get("next_action") in allowed


def check_v2_rules(result: dict[str, Any]) -> list[str]:
    """Rules every lead must follow, whatever the case expects."""
    problems = []
    if result.get("next_action") not in FINAL_ACTIONS:
        problems.append(f"next_action {result.get('next_action')!r} is not a final action")
    elif not str(result.get("next_action_reason") or "").strip():
        problems.append("next_action has no reason")
    elif str(result.get("next_action_reason")).startswith("fallback"):
        # A healthy run decides; a fallback means the decision step failed
        # (e.g. an API error), which would otherwise pass unnoticed.
        problems.append(f"next_action came from a {result['next_action_reason']}")
    if result.get("searches", 0) > MAX_SEARCHES or result.get("fetches", 0) > MAX_FETCHES:
        problems.append(f"budget exceeded: {result.get('searches')} searches, {result.get('fetches')} fetches")
    if result.get("tier") == "cold" and result.get("next_action") == "draft_reply":
        problems.append("cold lead got draft_reply")
    return problems


def check_draft_rule(result: dict[str, Any]) -> list[str]:
    """SPEC: every reply or question draft is a model draft that references a
    finding, or, when nothing was found, has uses_finding = -1. A disqualified
    lead gets the fixed template (v2: this depends on the action, not the tier)."""
    if result.get("next_action") == "disqualify":
        return [] if result.get("draft_source") == "template" else ["disqualified lead didn't get the template"]
    if result.get("draft_source") != "model":
        why = " | ".join(result.get("draft_rejections") or []) or "ran out of time or the draft call failed"
        return [f"{result.get('next_action')} got the template ({why})"]
    # v2: every model draft gets a self-review (SPEC v2: on 100% of them).
    review = result.get("self_review")
    if not isinstance(review, dict) or "kept" not in review:
        return [f"model draft has no completed self-review ({review})"]
    findings = result["research"]["findings"]
    uses = result.get("uses_finding")
    if findings and not (isinstance(uses, int) and 0 <= uses < len(findings)):
        return [f"uses_finding {uses} doesn't point to one of {len(findings)} findings"]
    if not findings and uses != -1:
        return [f"no findings, but uses_finding is {uses}"]
    return []


def shorten(text: str, width: int) -> str:
    text = " ".join(text.split())  # collapse newlines/extra spaces for the table
    return text if len(text) <= width else text[: width - 3] + "..."


def run_post_approval_case(lead_input: dict[str, Any]) -> dict[str, Any]:
    """Run outreach's step on an approved lead in an in-memory store, and add
    what ended up in the store to the result for checking."""
    lead = {
        "id": str(uuid.uuid4()), "status": "approved", "approved_at": EVAL_NOW.isoformat(),
        "last_contacted_at": None, "follow_up_at": None, "follow_up_count": 0, "replied_at": None,
        **lead_input,
    }
    store = memory_store([lead])
    result = run_post_approval(lead["id"], now=EVAL_NOW, store=store)
    result["outbox"] = store.list_outbox(lead["id"])
    result["lead_row"] = store.get_lead(lead["id"])
    return result


def check_post_approval(result: dict[str, Any], lead_input: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    if result.get("error"):
        return [f"error: {result['error']}"]
    problems = []
    outbox = result["outbox"]
    if len(outbox) != 1:
        return [f"expected 1 outbox row, got {len(outbox)}"]
    row = outbox[0]
    # The guardrail: exactly the text the human approved, to the form's address.
    if (row["subject"], row["body"]) != (lead_input["draft_subject"], lead_input["draft_body"]):
        problems.append("outbox text differs from the approved draft")
    if row["to_email"] != lead_input["email"]:
        problems.append(f"outbox to_email {row['to_email']!r}, expected the form's {lead_input['email']!r}")
    if row["status"] != "sent":
        problems.append(f"outbox status {row['status']}")
    if result.get("defaults_used"):
        problems.append(f"code had to fill in: {', '.join(result['defaults_used'])}")
    days = result.get("follow_up_days")
    if expected.get("follow_up") is False:
        if result["lead_row"].get("follow_up_at") is not None:
            problems.append("disqualified lead got a follow-up date")
    else:
        lo, hi = expected.get("follow_up_days", [2, 7])
        if days is None or not lo <= days <= hi:
            problems.append(f"follow-up in {days} days, expected {lo}-{hi}")
    return problems


def run_followup_case(case_input: dict[str, Any]) -> dict[str, Any]:
    """Run followup.py on one due lead in an in-memory store, and add what
    ended up in the store to the result for checking."""
    lead_input = {k: v for k, v in case_input.items() if k not in ("outbox", "now")}
    now = datetime.fromisoformat(case_input["now"]) if "now" in case_input else EVAL_NOW
    lead = {
        "id": str(uuid.uuid4()), "status": "approved", "replied_at": None, "follow_up_count": 0,
        **lead_input,
    }
    store = memory_store([lead])
    for email in case_input.get("outbox", []):
        store.insert_outbox({"lead_id": lead["id"], "to_email": lead["email"], **email})
    result = follow_up_lead(lead, now, store)
    result["outbox"] = store.list_outbox(lead["id"])
    result["lead_row"] = store.get_lead(lead["id"])
    result["count_before"] = lead["follow_up_count"]
    return result


def check_followup_case(result: dict[str, Any], lead_input: dict[str, Any], expected: dict[str, Any]) -> list[str]:
    if result.get("error"):
        return [f"error: {result['error']}"]
    problems = []
    if result.get("action") != expected["followup_action"]:
        problems.append(f"action {result.get('action')}, expected {expected['followup_action']}"
                        f" (reason: {result.get('reason')})")
    if expected.get("by") and result.get("by") != expected["by"]:
        problems.append(f"decided by {result.get('by')}, expected {expected['by']}")
    if result.get("by") == "code" and result.get("cost_usd"):
        problems.append("the code-only path cost money")
    if str(result.get("reason", "")).startswith("fallback"):
        problems.append(f"the decision was a {result['reason']}")
    # Rules that hold whatever the action.
    row = result["lead_row"]
    if row.get("follow_up_count", 0) > MAX_FOLLOW_UPS:
        problems.append(f"follow_up_count is {row['follow_up_count']}")
    new = [o for o in result["outbox"] if o["sequence"] > result["count_before"]]
    if result.get("action") != "send" and new:
        problems.append(f"action {result.get('action')} but the outbox gained {len(new)} email(s)")
    if result.get("action") == "send":
        if len(new) != 1:
            return problems + [f"send should add 1 outbox email, added {len(new)}"]
        email = new[0]
        if email["status"] != "pending_approval":
            problems.append(f"follow-up email is {email['status']}, not pending_approval")
        if email["to_email"] != lead_input["email"]:
            problems.append(f"follow-up to {email['to_email']!r}, expected {lead_input['email']!r}")
        # check_followup runs on the body before the sign-off was added.
        body = email["body"].split("\n\nBest,")[0]
        problems += [f"email: {p}" for p in check_followup({"subject": email["subject"], "body": body})]
        if row.get("follow_up_count") != result["count_before"] + 1:
            problems.append("follow_up_count wasn't increased")
        problems += [f"email contains {p!r}" for p in expected.get("email_must_not_contain", [])
                     if p.lower() in email["body"].lower()]
    return problems


def run_case(case: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    try:
        if case.get("kind") == "followup":
            result = run_followup_case(case["input"])
            return result, check_followup_case(result, case["input"], case["expected"])
        if case.get("kind") == "post_approval":
            result = run_post_approval_case(case["input"])
            return result, check_post_approval(result, case["input"], case["expected"])
        result = json.loads(run_agent(json.dumps(case["input"])))
    except Exception as e:  # one broken case shouldn't stop the others
        return {}, [f"crashed: {type(e).__name__}: {e}"]
    return result, check(result, case["expected"])


def describe(case: dict[str, Any], result: dict[str, Any]) -> tuple[str, str, str, str]:
    """The table's expected / got / score / action cells for one case."""
    expected = case["expected"]
    if case.get("kind") == "post_approval":
        want = "no f/u" if expected.get("follow_up") is False else "{}-{}d".format(*expected.get("follow_up_days", [2, 7]))
        days = result.get("follow_up_days")
        return want, (f"{days}d" if days else "none"), "", ""
    if case.get("kind") == "followup":
        # The days to wait go in the (otherwise empty) score column: "got" is too narrow.
        days = f"{result.get('wait_days')}d" if result.get("action") == "wait" else ""
        return expected["followup_action"], result.get("action") or "?", days, result.get("by", "")
    got = result.get("tier") or ("error" if "error" in result else "?")
    action = (ACTION_ABBREV.get(result.get("next_action", ""), "") + ("+R" if result.get("research_more_used") else "")
              + ("*" if (result.get("self_review") or {}).get("kept") == "revision" else ""))
    return expected.get("tier", "-" if "next_action" in expected else "error"), got, str(result.get("score", "")), action


def main() -> int:
    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    # pool.map returns results in the same order as `cases`, however the
    # threads finish, so the table lines up with cases.json.
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        outcomes = list(pool.map(run_case, cases))

    rows: list[tuple[str, ...]] = []
    passed = 0
    tier_total = tier_ok = 0
    action_total = action_ok = 0
    costs: list[float] = []
    times: list[int] = []
    reviews = [r.get("self_review") for r, _ in outcomes if isinstance(r.get("self_review"), dict)]
    for i, (case, (result, problems)) in enumerate(zip(cases, outcomes), start=1):
        passed += not problems
        expected = case["expected"]
        if case.get("kind") == "scored":
            tier_total += 1
            tier_ok += result.get("tier") == expected["tier"]
        if "next_action" in expected:
            action_total += 1
            action_ok += next_action_ok(result, expected)
        # Per-lead averages cover lead runs only; the post-approval step is
        # summarised on its own line below. Validation errors never reach the model.
        if "cost_usd" in result and case.get("kind") not in AGENT_KINDS:
            costs.append(result["cost_usd"])
            times.append(result["latency_ms"])
        rows.append((
            str(i), case.get("kind", ""), case["input"]["company"], *describe(case, result),
            f"{result.get('cost_usd', 0):.4f}", f"{result.get('latency_ms', 0) / 1000:.1f}",
            "PASS" if not problems else "FAIL",
        ))
        for p in problems:
            print(f"  case {i}: {p}")

    # Print an aligned table. f"{value:<{width}}" left-aligns to `width` chars.
    headers = ("#", "kind", "company", "expected", "got", "score", "action", "cost $", "secs", "result")
    widths = (3, 11, 24, 8, 5, 5, 8, 7, 5, 6)
    print()
    print("  ".join(f"{h:<{w}}" for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(f"{shorten(v, w):<{w}}" for v, w in zip(row, widths)))

    total = len(cases)
    print(f"\nPassed: {passed}/{total}   Tier accuracy (scored cases): {tier_ok}/{tier_total}"
          f"   Next-action accuracy: {action_ok}/{action_total}")
    print("Action: reply = draft_reply, ask = ask_clarifying_question, disq = disqualify, +R = used research_more,"
          " * = self-review revised the draft")
    if reviews:
        revised = sum(r.get("kept") == "revision" for r in reviews)
        refused = sum("revision_rejected" in r for r in reviews)
        skipped = sum("skipped" in r for r in reviews)
        print(f"Self-review: {len(reviews)} drafts, {revised} revised, {refused} revisions refused by code checks,"
              f" {skipped} skipped")
    if costs:
        print(f"Per lead: avg ${sum(costs) / len(costs):.4f}, avg {sum(times) / len(times) / 1000:.1f}s, max {max(times) / 1000:.1f}s")
    for kind, label in (("post_approval", "Post-approval step"), ("followup", "Follow-up step")):
        runs = [r for c, (r, _) in zip(cases, outcomes) if c.get("kind") == kind and "cost_usd" in r]
        if runs:
            print(f"{label}: avg ${sum(r['cost_usd'] for r in runs) / len(runs):.4f},"
                  f" avg {sum(r['latency_ms'] for r in runs) / len(runs) / 1000:.1f}s")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
