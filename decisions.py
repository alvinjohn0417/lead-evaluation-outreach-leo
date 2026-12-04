"""The rules for every human decision, in one place (v3).

Two front ends use these: approve.py (a terminal) and server.py (n8n and
Telegram). Before v3 the rules lived inside approve.py, mixed with print()
and input(). A second copy in the server would sooner or later drift, and a
guardrail that holds in one front end but not the other is no guardrail. So
both call these functions, and each only presents the result in its own way.

Each decision comes in two parts:
  check_*   read-only: may this decision happen at all? approve.py shows
            the draft between the check and the change, so a person sees
            what they're about to approve.
  the rest  check again, then change. The change itself is atomic in the
            database (it only matches a row still in the expected state),
            so two approvals at the same moment can't both win.

Nothing here prints, asks or sends. Database errors (db.DbError) are not
caught: each front end reports them its own way.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from store import Store

# Outcome codes. server.py maps them to HTTP statuses.
OK = "ok"
NOT_FOUND = "not_found"
CONFLICT = "conflict"  # already decided, or someone else decided first
REFUSED = "refused"    # a rule says no (e.g. the lead already replied)


@dataclass
class Outcome:
    code: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.code == OK


# --- A lead's first draft -----------------------------------------------------------

def check_lead_pending(lead_id: str, store: Store) -> Outcome:
    """OK (with the lead in data["lead"]) if the lead can still be approved or rejected."""
    lead = store.get_lead(lead_id)
    if lead is None:
        return Outcome(NOT_FOUND, f"No lead with id {lead_id}.")
    if lead["status"] != "pending_approval":
        return Outcome(CONFLICT, f"Refused: this lead is already {lead['status']}.", {"lead": lead})
    return Outcome(OK, "", {"lead": lead})


def decide_lead(lead_id: str, approve: bool, store: Store, now: str) -> Outcome:
    """Approve or reject a pending lead. On approval the caller runs the
    post-approval step (outreach.run_post_approval) next. That isn't done
    here, so a failure there can't undo or hide the human's decision."""
    checked = check_lead_pending(lead_id, store)
    if not checked.ok:
        return checked
    new_status = "approved" if approve else "rejected"
    # approved_at records when a human said yes; a rejection leaves it empty.
    if not store.set_status(lead_id, new_status, now if approve else None):
        # Someone else changed it between our read and our update.
        return Outcome(CONFLICT, "Refused: the lead is no longer pending_approval.")
    return Outcome(OK, f"Lead {lead_id} is now {new_status}.", {"status": new_status})


def record_replied(lead_id: str, store: Store, now: str) -> Outcome:
    """The lead answered: record it, which stops follow-ups."""
    lead = store.get_lead(lead_id)
    if lead is None:
        return Outcome(NOT_FOUND, f"No lead with id {lead_id}.")
    if lead.get("replied_at"):
        at = lead["replied_at"][:16].replace("T", " ")
        return Outcome(CONFLICT, f"Refused: a reply was already recorded at {at} UTC.")
    if not store.record_reply(lead_id, now):
        # record_reply only matches approved or closed leads: a lead we never
        # emailed can't have replied to us.
        return Outcome(REFUSED, f"Refused: this lead is {lead['status']}; only an approved or closed lead can reply.")
    return Outcome(OK, f"Reply recorded for {lead['company']}. No more follow-ups for this lead.",
                   {"replied_at": now})


# --- A follow-up email waiting in the outbox ------------------------------------------

def check_outbox_email(outbox_id: str, approve: bool, store: Store) -> Outcome:
    """OK (with data["email"] and data["lead"]) if this follow-up can be decided.

    Approving is refused if the lead replied or was closed since the email was
    drafted: a follow-up to someone who already answered would be wrong.
    Rejecting is always allowed.
    """
    email = store.get_outbox(outbox_id)
    if email is None:
        return Outcome(NOT_FOUND, f"No outbox email with id {outbox_id}.")
    if email["status"] != "pending_approval":
        return Outcome(CONFLICT, f"Refused: this email is already {email['status']}.", {"email": email})
    lead = store.get_lead(email["lead_id"])
    if lead is None:  # can't happen with the foreign key; checked anyway
        return Outcome(REFUSED, "Refused: the email's lead no longer exists.")
    if approve and (lead.get("replied_at") or lead["status"] != "approved"):
        why = "replied" if lead.get("replied_at") else f"is {lead['status']}"
        return Outcome(REFUSED, f"Refused: the lead {why}, so this follow-up shouldn't go out.",
                       {"email": email, "lead": lead})
    return Outcome(OK, "", {"email": email, "lead": lead})


def decide_outbox_email(
    outbox_id: str, approve: bool, store: Store, now: str, approved_status: str = "sent",
) -> Outcome:
    """Approve or reject one pending follow-up email.

    approved_status: "sent" for a simulated send; "approved" when n8n sends
    it (v3), and it becomes "sent" when n8n confirms (confirm_sent).
    """
    checked = check_outbox_email(outbox_id, approve, store)
    if not checked.ok:
        return checked
    email, lead = checked.data["email"], checked.data["lead"]
    new_status = approved_status if approve else "rejected"
    if not store.decide_outbox(outbox_id, new_status, now):
        return Outcome(CONFLICT, "Refused: the email is no longer pending_approval.")
    if approve:
        # A follow-up is a contact too. Recorded at approval even when n8n
        # sends it a moment later: close enough for "when did we last write".
        store.mark_contacted(lead["id"], now)
    if new_status == "sent":
        message = f"Follow-up to {email['to_email']} recorded as sent (simulated; nothing is emailed)."
    elif new_status == "approved":
        message = f"Follow-up to {email['to_email']} approved; it counts as sent once n8n confirms the send."
    else:
        message = "Follow-up rejected. It counts toward the follow-up limit and won't be sent."
    return Outcome(OK, message, {"status": new_status, "email": store.get_outbox(outbox_id), "lead": lead})


# --- n8n confirms a real send (v3) ---------------------------------------------------

def confirm_sent(outbox_id: str, sent_to: str, store: Store, now: str) -> Outcome:
    """n8n's Gmail node sent an approved email: mark it sent. Only an
    'approved' row changes, once, so a repeated confirmation is a conflict
    rather than a second record of the same send."""
    email = store.get_outbox(outbox_id)
    if email is None:
        return Outcome(NOT_FOUND, f"No outbox email with id {outbox_id}.")
    if email["status"] != "approved":
        return Outcome(CONFLICT, f"Refused: this email is {email['status']}, not approved.", {"email": email})
    if not store.confirm_outbox_sent(outbox_id, now, sent_to):
        return Outcome(CONFLICT, "Refused: the email is no longer approved.")
    return Outcome(OK, f"Recorded as sent to {sent_to}.", {"status": "sent", "email": store.get_outbox(outbox_id)})
