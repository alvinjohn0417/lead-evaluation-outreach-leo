"""Human approval of a lead's draft: the step between the agent and sending.

Usage:
  py approve.py <lead_id>            show the draft, ask y/N, approve on "y"
  py approve.py <lead_id> --reject   same, but sets status "rejected"
  py approve.py <lead_id> --yes      skip the question (for scripts and tests)
  py approve.py <lead_id> --replied  the lead answered: record it, stop follow-ups
  py approve.py --outbox <id>        approve a follow-up email (marks it sent)
  py approve.py --outbox <id> --reject   reject it instead

Only a lead still in pending_approval can change, so running it twice is
refused. The same goes for an outbox email: only a pending one can change.

v2: approving also runs the post-approval step (outreach.py): the approved
email goes into the outbox, the contact is logged and a follow-up check is
scheduled. v3: with SEND_MODE=simulate the outbox row is "sent" at once
(nothing is emailed); with SEND_MODE=n8n it's "approved" and waits for n8n
to send it and confirm (see sending.py). Unsafe send settings refuse the
approval before anything changes. If that step
fails, the lead stays approved and you can retry with `py outreach.py <id>`.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from db import DbError
from decisions import (
    REFUSED, check_lead_pending, check_outbox_email, decide_lead, decide_outbox_email, record_replied,
)
from outreach import run_post_approval
from sending import SendConfigError, send_config
from store import db_store


def main(argv: list[str], ask: Callable[[str], str] = input) -> int:
    """Run the approval flow. Returns the exit code.

    `ask` is the function that asks the question: input() normally, a stub in
    tests, so the flow can be tested without anyone typing.

    The rules themselves live in decisions.py, shared with the HTTP API
    (server.py); this file only shows, asks and prints.
    """
    args = _parse_args(argv)
    if args.outbox:
        return decide_follow_up_email(args.outbox, args.reject, args.yes, ask)
    if args.replied:
        return replied(args.lead_id)
    approve = not args.reject
    store = db_store()
    outbox_status = "sent"
    if approve:  # rejecting sends nothing, so the send settings don't matter
        try:
            outbox_status = send_config().status_on_approval
        except SendConfigError as e:
            print(f"Refused: {e}")
            return 1
    try:
        checked = check_lead_pending(args.lead_id, store)
        if not checked.ok:
            print(checked.message)
            return 1

        print(format_lead(checked.data["lead"]))
        if not args.yes and not _confirm(ask, "approved" if approve else "rejected"):
            print("Nothing changed.")
            return 0
        outcome = decide_lead(args.lead_id, approve, store, _now())
    except DbError as e:
        print(f"Error: {e}")
        return 1

    print(outcome.message)
    if not outcome.ok:
        return 1
    if approve:
        return after_approval(args.lead_id, outbox_status)
    return 0


def after_approval(lead_id: str, outbox_status: str = "sent") -> int:
    """Run the post-approval step and report it. Returns the exit code.

    The approval itself already happened and stays: a failure here only
    means the outbox/follow-up part needs a retry.
    """
    try:
        result = run_post_approval(lead_id, outbox_status=outbox_status)
    except Exception as e:  # run_post_approval shouldn't raise; this is a safety net
        result = {"error": f"{type(e).__name__}: {e}"}
    if result.get("error"):
        print(f"The lead is approved, but the post-approval step failed: {result['error']}")
        print(f"Retry it with:  py outreach.py {lead_id}")
        return 1
    if result.get("already_done"):
        print("Post-approval step was already done earlier.")
        return 0
    if not result.get("outbox_new"):
        print(f"Outbox: the approved email to {result['to_email']} was already in the outbox.")
    elif result.get("outbox_status", "sent") == "sent":
        print(f"Outbox: the approved email to {result['to_email']} recorded as sent (simulated; nothing is emailed).")
    else:
        print(f"Outbox: the approved email to {result['to_email']} is approved and waits for n8n to send it "
              "(GET /outbox/pending lists it under awaiting_send).")
    if result.get("follow_up_at"):
        print(f"Follow-up check: {result['follow_up_at'][:10]} ({result['follow_up_days']} days).")
    else:
        print("No follow-up: this lead was disqualified.")
    if result.get("defaults_used"):
        print(f"(Done by code with defaults: {', '.join(result['defaults_used'])}.)")
    return 0


def replied(lead_id: str) -> int:
    """Record that the lead answered. Stops follow-ups (followup.py only looks
    at leads with no reply). No y/N question: it records a fact rather than
    sending anything."""
    try:
        outcome = record_replied(lead_id, db_store(), _now())
    except DbError as e:
        print(f"Error: {e}")
        return 1
    print(outcome.message)
    return 0 if outcome.ok else 1


def decide_follow_up_email(outbox_id: str, reject: bool, yes: bool, ask: Callable[[str], str]) -> int:
    """Approve (mark sent) or reject one pending follow-up email from followup.py.

    Approving is refused if the lead has replied or was closed since the email
    was drafted (see decisions.check_outbox_email). Rejecting is always allowed.
    """
    store = db_store()
    try:
        config = send_config()
    except SendConfigError as e:
        if not reject:  # rejecting sends nothing, so the send settings don't matter
            print(f"Refused: {e}")
            return 1
        config = None
    try:
        checked = check_outbox_email(outbox_id, not reject, store)
        if not checked.ok:
            print(checked.message)
            if checked.code == REFUSED and "email" in checked.data:
                print(f"Reject it with:  py approve.py --outbox {outbox_id} --reject")
            return 1

        print(format_email(checked.data["email"], checked.data["lead"]))
        if not yes and not _confirm(ask, "rejected" if reject else "approved", "follow-up email"):
            print("Nothing changed.")
            return 0
        approved_status = config.status_on_approval if config else "sent"
        outcome = decide_outbox_email(outbox_id, not reject, store, _now(), approved_status)
    except DbError as e:
        print(f"Error: {e}")
        return 1
    print(outcome.message)
    return 0 if outcome.ok else 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def format_email(email: dict[str, Any], lead: dict[str, Any]) -> str:
    """A follow-up email as plain text, with enough about the lead to judge it."""
    return "\n".join([
        f"Follow-up #{email['sequence']} for {lead['name']}, {lead['company']}",
        f"Their message: {lead['message']}",
        f"To:      {email['to_email']}",
        f"Subject: {email['subject']}",
        "",
        email["body"],
        "",
    ])


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Approve or reject a lead's draft or a follow-up email.")
    parser.add_argument("lead_id", nargs="?", help="the lead (not used with --outbox)")
    parser.add_argument("--outbox", metavar="OUTBOX_ID", help="approve or reject this follow-up email instead")
    parser.add_argument("--replied", action="store_true", help="record that the lead replied")
    parser.add_argument("--reject", action="store_true", help="set status rejected instead")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = parser.parse_args(argv)
    # Exactly one target: a lead, or an outbox email. parser.error() prints
    # the problem and exits with code 2, argparse's code for bad arguments.
    if bool(args.lead_id) == bool(args.outbox):
        parser.error("give either a lead_id or --outbox OUTBOX_ID")
    if args.replied and (args.outbox or args.reject):
        parser.error("--replied goes with a lead_id only")
    return args


def _confirm(ask: Callable[[str], str], new_status: str, what: str = "draft") -> bool:
    """Only an explicit "y" or "yes" counts. Anything else, including just
    pressing Enter, means no: the safe default for an irreversible step."""
    verb = "Reject" if new_status == "rejected" else "Approve"
    try:
        answer = ask(f"{verb} this {what}? [y/N] ")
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
