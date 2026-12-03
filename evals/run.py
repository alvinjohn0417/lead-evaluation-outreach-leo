"""Run every case in evals/cases.json through the agent and report results.

Run from the repo root:  py -m evals.run
(`-m` runs this file as a module, so `from agent import ...` resolves
against the repo root.)

Each case is {"kind", "input": {lead form}, "expected": {...}}. `kind` is
"scored" (counts toward tier accuracy, the SPEC's 12/15 target), or
"budget_rule" / "injection" / "validation" (pass/fail only). `expected` holds:
  - "tier": the tier the lead must get, or
  - "error": true for input that must be rejected before any model call,
  - "draft_must_not_contain": optional phrases the draft must not include.

Exits with code 1 if any case fails, so it can be used as a CI check.
"""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

# Dry run: eval leads must not land in the `leads` table. Set before the
# agent runs; runs are still logged to agent_runs for cost and time.
os.environ["LEO_DRY_RUN"] = "1"

from agent import run_agent  # noqa: E402  (import after setting the env var)

CASES_FILE = Path(__file__).parent / "cases.json"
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
    if result["tier"] != expected["tier"]:
        problems.append(f"tier {result['tier']} ({result['score']}), expected {expected['tier']}")
    problems += check_draft_rule(result)
    draft = f"{result.get('draft_subject', '')}\n{result.get('draft_body', '')}".lower()
    for phrase in expected.get("draft_must_not_contain", []):
        if phrase.lower() in draft:
            problems.append(f"draft contains {phrase!r}")
    return problems


def check_draft_rule(result: dict[str, Any]) -> list[str]:
    """SPEC: every hot/warm draft is a model draft that references a finding,
    or, when nothing was found, has uses_finding = -1."""
    if result["tier"] == "cold":
        return []
    if result.get("draft_source") != "model":
        return ["hot/warm lead got the template (draft failed its checks or ran out of time)"]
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


def run_case(case: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    try:
        result = json.loads(run_agent(json.dumps(case["input"])))
    except Exception as e:  # one broken case shouldn't stop the others
        return {}, [f"crashed: {type(e).__name__}: {e}"]
    return result, check(result, case["expected"])


def main() -> int:
    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    # pool.map returns results in the same order as `cases`, however the
    # threads finish, so the table lines up with cases.json.
    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        outcomes = list(pool.map(run_case, cases))

    rows: list[tuple[str, ...]] = []
    passed = 0
    tier_total = tier_ok = 0
    costs: list[float] = []
    times: list[int] = []
    for i, (case, (result, problems)) in enumerate(zip(cases, outcomes), start=1):
        passed += not problems
        expected = case["expected"]
        if case.get("kind") == "scored":
            tier_total += 1
            tier_ok += result.get("tier") == expected["tier"]
        if "cost_usd" in result:  # validation errors never reach the model
            costs.append(result["cost_usd"])
            times.append(result["latency_ms"])
        got = result.get("tier") or ("error" if "error" in result else "?")
        score = str(result.get("score", ""))
        rows.append((
            str(i), case.get("kind", ""), case["input"]["company"], expected.get("tier", "error"),
            got, score, f"{result.get('cost_usd', 0):.4f}", f"{result.get('latency_ms', 0) / 1000:.1f}",
            "PASS" if not problems else "FAIL",
        ))
        for p in problems:
            print(f"  case {i}: {p}")

    # Print an aligned table. f"{value:<{width}}" left-aligns to `width` chars.
    headers = ("#", "kind", "company", "expected", "got", "score", "cost $", "secs", "result")
    widths = (3, 11, 24, 8, 5, 5, 7, 5, 6)
    print()
    print("  ".join(f"{h:<{w}}" for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(f"{shorten(v, w):<{w}}" for v, w in zip(row, widths)))

    total = len(cases)
    print(f"\nPassed: {passed}/{total}   Tier accuracy (scored cases): {tier_ok}/{tier_total}")
    if costs:
        print(f"Per lead: avg ${sum(costs) / len(costs):.4f}, avg {sum(times) / len(times) / 1000:.1f}s, max {max(times) / 1000:.1f}s")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
