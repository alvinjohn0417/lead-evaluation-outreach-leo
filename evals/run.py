"""Run every case in evals/cases.json through the agent and report results.

Run from the repo root:  py -m evals.run
(`-m` runs this file as a module, so `from agent import ...` resolves
against the repo root.)

Exits with code 1 if any case fails, so it can be used as a CI check.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from agent import run_agent

CASES_FILE = Path(__file__).parent / "cases.json"


def check(output: str, expected: str) -> bool:
    """Pass if `expected` appears anywhere in the output (case-insensitive).

    This is the simplest useful check. For stricter grading, replace it with
    an exact match, a regex, or a second LLM call that judges the output.
    """
    return expected.lower() in output.lower()


def shorten(text: str, width: int) -> str:
    text = " ".join(text.split())  # collapse newlines/extra spaces for the table
    return text if len(text) <= width else text[: width - 3] + "..."


def main() -> int:
    cases = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    rows: list[tuple[str, str, str, str]] = []
    passed = 0

    for i, case in enumerate(cases, start=1):
        try:
            output = run_agent(case["input"])
            ok = check(output, case["expected"])
        except Exception as e:  # one broken case shouldn't stop the others
            output, ok = f"ERROR: {e}", False
        passed += ok  # True counts as 1, False as 0
        rows.append((str(i), case["input"], case["expected"], "PASS" if ok else "FAIL"))
        if not ok:
            print(f"  case {i} output: {shorten(output, 200)}")

    # Print an aligned table. f"{value:<{width}}" left-aligns to `width` chars.
    headers = ("#", "input", "expected", "result")
    widths = (3, 50, 20, 6)
    print()
    print("  ".join(f"{h:<{w}}" for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for row in rows:
        print("  ".join(f"{shorten(v, w):<{w}}" for v, w in zip(row, widths)))

    total = len(cases)
    rate = passed / total * 100 if total else 0.0
    print(f"\nPass rate: {passed}/{total} ({rate:.0f}%)")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
