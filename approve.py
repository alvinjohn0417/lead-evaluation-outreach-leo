"""Human approval of a lead's draft: the step between the agent and sending.

Usage:
  py approve.py <lead_id>            show the draft, ask y/N, approve on "y"
  py approve.py <lead_id> --reject   same, but sets status "rejected"
  py approve.py <lead_id> --yes      skip the question (for scripts and tests)

Only a lead still in pending_approval can change, so running it twice is
refused.

v2: approving also runs the post-approval step (outreach.py): the approved
email goes into the outbox as sent (simulated; nothing is really emailed),
the contact is logged and a follow-up check is scheduled. If that step
fails, the lead stays approved and you can retry with `py outreach.py <id>`.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from db import DbError, get_lead, set_status
from outreach import run_post_approval


def main(argv: list[str], ask: Callable[[str], str] = input) -> int:
    """Run the approval flow. Returns the exit code.

    `ask` is the function that asks the question: input() normally, a stub in
    tests, so the flow can be tested without anyone typing.
    """
    args = _parse_args(argv)
    new_status = "rejected" if args.reject else "approved"
    try:
        lead = get_lead(args.lead_id)
        if lead is None:
            print(f"No lead with id {args.lead_id}.")
            return 1
        if lead["status"] != "pending_approval":
            print(f"Refused: this lead is already {lead['status']}.")
            return 1

        print(format_lead(lead))
        if not args.yes and not _confirm(ask, new_status):
            print("Nothing changed.")
            return 0

        # approved_at records when a human said yes; a rejection leaves it empty.
        approved_at = datetime.now(timezone.utc).isoformat() if new_status == "approved" else None
        if not set_status(args.lead_id, new_status, approved_at):
            # Someone else changed it between our read and our update.
            print("Refused: the lead is no longer pending_approval.")
            return 1
    except DbError as e:
        print(f"Error: {e}")
        return 1

    print(f"Lead {args.lead_id} is now {new_status}.")
    if new_status == "approved":
        return after_approval(args.lead_id)
    return 0


def after_approval(lead_id: str) -> int:
    """Run the post-approval step and report it. Returns the exit code.

    The approval itself already happened and stays: a failure here only
    means the outbox/follow-up part needs a retry.
    """
    try:
        result = run_post_approval(lead_id)
    except Exception as e:  # run_post_approval shouldn't raise; this is a safety net
        result = {"error": f"{type(e).__name__}: {e}"}
    if result.get("error"):
        print(f"The lead is approved, but the post-approval step failed: {result['error']}")
        print(f"Retry it with:  py outreach.py {lead_id}")
        return 1
    if result.get("already_done"):
        print("Post-approval step was already done earlier.")
        return 0
    sent = "recorded as sent" if result.get("outbox_new") else "was already in the outbox"
    print(f"Outbox: the approved email to {result['to_email']} {sent} (simulated; nothing is emailed).")
    if result.get("follow_up_at"):
        print(f"Follow-up check: {result['follow_up_at'][:10]} ({result['follow_up_days']} days).")
    else:
        print("No follow-up: this lead was disqualified.")
    if result.get("defaults_used"):
        print(f"(Done by code with defaults: {', '.join(result['defaults_used'])}.)")
    return 0


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Approve or reject a lead's draft.")
    parser.add_argument("lead_id")
    parser.add_argument("--reject", action="store_true", help="set status rejected instead")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    return parser.parse_args(argv)


def _confirm(ask: Callable[[str], str], new_status: str) -> bool:
    """Only an explicit "y" or "yes" counts. Anything else, including just
    pressing Enter, means no: the safe default for an irreversible step."""
    verb = "Reject" if new_status == "rejected" else "Approve"
    try:
        answer = ask(f"{verb} this draft? [y/N] ")
    except EOFError:  # no input available (e.g. run from a script)
        return False
    return answer.strip().lower() in ("y", "yes")


def format_lead(lead: dict[str, Any]) -> str:
    """The lead as plain text: who, the score and why, the evidence, the draft."""
    criteria = lead.get("criteria") or {}
    findings = (lead.get("research") or {}).get("findings") or []
    lines = [
        f"Lead {lead['id']}  ({lead['created_at'][:16].replace('T', ' ')} UTC)",
        f"From:    {lead['name']} <{lead['email']}>, {lead['company']} ({lead['website']})",
        f"Message: {lead['message']}",
        f"Score:   {lead['score']} -> {lead['tier'].upper()}   (stopped: {lead['stopped_reason']})",
        "Criteria:",
        *(f"  [{'x' if c.get('met') else ' '}] {key}: {c.get('reason', '')}" for key, c in criteria.items()),
        "Findings:" if findings else "Findings: none (nothing reliable found)",
        *(f"  {i}. {f['claim']}\n     {f['source_url']}" for i, f in enumerate(findings)),
        "",
        f"Draft ({lead['draft_source']}):",
        f"Subject: {lead['draft_subject']}",
        "",
        lead["draft_body"] or "",
        "",
    ]
    return "\n".join(lines)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
