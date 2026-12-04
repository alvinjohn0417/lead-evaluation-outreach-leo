"""What a human sees before approving (v3): the API's summaries and the
plain text n8n posts to Telegram.

The text is built here, in code, rather than in n8n expressions: it's the
same whichever endpoint returns it, it can be tested, and n8n only copies
one field into the Telegram node.

Two versions of each text:
  approval_text   plain text, for anything that isn't Telegram.
  telegram_text   the same, escaped for Telegram's (legacy) Markdown.
n8n's Telegram "send and wait" node always sends with parse_mode Markdown
(checked in n8n 2.35's source; it can't be turned off). The lead's own words
are in the message, so without escaping, a `_` or `*` in them would turn on
formatting, or an unmatched one would make Telegram refuse the whole message
("can't parse entities"), and the approval would never arrive.
"""

from __future__ import annotations

import re
from typing import Any

# Telegram rejects messages over 4096 characters. A long draft is cut (the
# full text stays in the database and the API response), with room to spare.
MAX_TEXT_CHARS = 3500

ACTION_LABELS = {
    "draft_reply": "reply",
    "ask_clarifying_question": "ask a clarifying question",
    "disqualify": "disqualify (polite decline)",
}


def approval_summary(lead: dict[str, Any]) -> dict[str, Any]:
    """Everything n8n needs to ask for approval of a lead's first email.
    `lead` is a `leads` row (or the same fields from run_lead)."""
    return {
        "lead_id": lead.get("id"),
        "name": lead.get("name"),
        "company": lead.get("company"),
        "website": lead.get("website"),
        "message": lead.get("message"),
        "score": lead.get("score"),
        "tier": lead.get("tier"),
        "next_action": lead.get("next_action"),
        "next_action_reason": lead.get("next_action_reason"),
        "draft_subject": lead.get("draft_subject"),
        "draft_body": lead.get("draft_body"),
        "status": lead.get("status"),
        "stopped_reason": lead.get("stopped_reason"),
        "approval_needed": lead.get("status") == "pending_approval",
        "approval_text": approval_text(lead),
        "telegram_text": telegram_escape(approval_text(lead)),
    }


def approval_text(lead: dict[str, Any]) -> str:
    """The Telegram message for a new lead: who, how good a fit, what the
    agent wants to do and why, and the exact email."""
    tier = str(lead.get("tier") or "?").upper()
    action = ACTION_LABELS.get(str(lead.get("next_action")), str(lead.get("next_action")))
    lines = [
        f"New lead: {lead.get('company')} ({lead.get('name')})",
        f"{tier}, score {lead.get('score')}. Next action: {action}",
        f"Why: {lead.get('next_action_reason') or '-'}",
    ]
    if lead.get("stopped_reason") not in (None, "complete"):
        lines.append(f"Note: the agent stopped early ({lead.get('stopped_reason')}); check the draft carefully.")
    lines += [
        "",
        f"Their message: {lead.get('message')}",
        "",
        f"Subject: {lead.get('draft_subject')}",
        "",
        str(lead.get("draft_body") or ""),
    ]
    return _fit("\n".join(lines))


def follow_up_summary(email: dict[str, Any], lead: dict[str, Any]) -> dict[str, Any]:
    """Everything n8n needs to ask for approval of one follow-up email."""
    return {
        "outbox_id": email.get("id"),
        "lead_id": email.get("lead_id"),
        "sequence": email.get("sequence"),
        "status": email.get("status"),
        "company": lead.get("company"),
        "name": lead.get("name"),
        "subject": email.get("subject"),
        "body": email.get("body"),
        "created_at": email.get("created_at"),
        "approval_text": follow_up_text(email, lead),
        "telegram_text": telegram_escape(follow_up_text(email, lead)),
    }


def follow_up_text(email: dict[str, Any], lead: dict[str, Any]) -> str:
    """The Telegram message for a follow-up email."""
    return _fit("\n".join([
        f"Follow-up #{email.get('sequence')} for {lead.get('company')} ({lead.get('name')})",
        f"No reply since our last email. Their original message: {lead.get('message')}",
        "",
        f"Subject: {email.get('subject')}",
        "",
        str(email.get("body") or ""),
    ]))


def telegram_escape(text: str) -> str:
    """Escape Telegram's legacy Markdown: a backslash before _ * ` and [
    makes Telegram show the character instead of starting formatting.
    (The same rule is repeated in the n8n workflows' notice nodes.)"""
    return re.sub(r"([_*`\[])", r"\\\1", text)


def _fit(text: str) -> str:
    if len(text) <= MAX_TEXT_CHARS:
        return text
    return text[: MAX_TEXT_CHARS - 40].rstrip() + "\n\n[cut: full text in the API response]"
