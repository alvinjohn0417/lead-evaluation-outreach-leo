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
email goes into the outbox as sent (simulated; nothing is really emailed),
the contact is logged and a follow-up check is scheduled. If that step
fails, the lead stays approved and you can retry with `py outreach.py <id>`.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from db import DbError, decide_outbox, get_lead, get_outbox, mark_contacted, record_reply, set_status
from outreach import run_post_approval


def main(argv: list[str], ask: Callable[[str], str] = input) -> int:
    """Run the approval flow. Returns the exit code.

    `ask` is the function that asks the question: input() normally, a stub in
    tests, so the flow can be tested without anyone typing.
    """
    args = _parse_args(argv)
    if args.outbox:
        return decide_follow_up_email(args.outbox, args.reject, args.yes, ask)
    if args.replied:
        return replied(args.lead_id)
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


def replied(lead_id: str) -> int:
    """Record that the lead answered. Stops follow-ups (followup.py only looks
    at leads with no reply). No y/N question: it records a fact rather than
    sending anything."""
    try:
        lead = get_lead(lead_id)
        if lead is None:
            print(f"No lead with id {lead_id}.")
            return 1
        if lead.get("replied_at"):
            print(f"Refused: a reply was already recorded at {lead['replied_at'][:16].replace('T', ' ')} UTC.")
            return 1
        if not record_reply(lead_id, datetime.now(timezone.utc).isoformat()):
            # record_reply only matches approved or closed leads: a lead we
            # never emailed can't have replied to us.
            print(f"Refused: this lead is {lead['status']}; only an approved or closed lead can reply.")
            return 1
    except DbError as e:
        print(f"Error: {e}")
        return 1
    print(f"Reply recorded for {lead['company']}. No more follow-ups for this lead.")
    return 0


def decide_follow_up_email(outbox_id: str, reject: bool, yes: bool, ask: Callable[[str], str]) -> int:
    """Approve (mark sent) or reject one pending follow-up email from followup.py.

    Approving is refused if the lead has replied or was closed since the email
    was drafted: a follow-up to someone who already answered would be wrong.
    Rejecting is always allowed.
    """
    try:
        email = get_outbox(outbox_id)
        if email is None:
            print(f"No outbox email with id {outbox_id}.")
            return 1
        if email["status"] != "pending_approval":
            print(f"Refused: this email is already {email['status']}.")
            return 1
        lead = get_lead(email["lead_id"])
        if lead is None:  # can't happen with the foreign key; checked anyway
            print("Refused: the email's lead no longer exists.")
            return 1
        if not reject and (lead.get("replied_at") or lead["status"] != "approved"):
            why = "replied" if lead.get("replied_at") else f"is {lead['status']}"
            print(f"Refused: the lead {why}, so this follow-up shouldn't go out. "
                  f"Reject it with:  py approve.py --outbox {outbox_id} --reject")
            return 1

        print(format_email(email, lead))
        new_status = "rejected" if reject else "sent"
        if not yes and not _confirm(ask, "rejected" if reject else "approved", "follow-up email"):
            print("Nothing changed.")
            return 0
        now = datetime.now(timezone.utc).isoformat()
        if not decide_outbox(outbox_id, new_status, now):
            print("Refused: the email is no longer pending_approval.")
            return 1
        if new_status == "sent":
            mark_contacted(lead["id"], now)  # a sent follow-up is a contact too
    except DbError as e:
        print(f"Error: {e}")
        return 1
    if new_status == "sent":
        print(f"Follow-up to {email['to_email']} recorded as sent (simulated; nothing is emailed).")
    else:
        print("Follow-up rejected. It counts toward the follow-up limit and won't be sent.")
    return 0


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
