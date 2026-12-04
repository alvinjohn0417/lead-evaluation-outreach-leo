"""How an approved email leaves L.E.O. (v3): settings and the email n8n sends.

L.E.O. never talks to Gmail itself. When a human approves an email, the API
answers n8n with the exact email to send, and n8n's Gmail node sends it.
This file decides what that answer contains.

Settings (.env):
  SEND_MODE=simulate   (default) nothing is emailed; approval marks the
                       outbox row 'sent' at once, as in v2.
  SEND_MODE=n8n        n8n sends it; the row is 'approved' until n8n
                       confirms with POST /outbox/{id}/sent.
  TEST_RECIPIENT=you@example.com
                       every email goes here instead of to the lead, with
                       the lead's address in the subject.
  LEO_ALLOW_REAL_SEND=1
                       needed for SEND_MODE=n8n with no TEST_RECIPIENT, i.e.
                       emailing real leads. Without it L.E.O. refuses: a
                       forgotten line in .env must never email a real lead.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from lead import EMAIL_RE

SEND_MODES = ("simulate", "n8n")


class SendConfigError(Exception):
    """The send settings are missing, invalid or unsafe. Raised BEFORE any
    approval changes the database, so a bad setting can't leave a lead
    approved with no email to send."""


@dataclass(frozen=True)
class SendConfig:
    mode: str                  # "simulate" or "n8n"
    test_recipient: str | None
    allow_real_send: bool

    @property
    def sends(self) -> bool:
        """True if n8n should really send the email."""
        return self.mode == "n8n"

    @property
    def status_on_approval(self) -> str:
        """The outbox status an approved email gets. With a real send it's
        'approved' until n8n confirms; a simulated send is done at once."""
        return "approved" if self.sends else "sent"


def send_config() -> SendConfig:
    """Read and check the settings. Raises SendConfigError if they're unsafe.

    Read on every approval rather than once at startup, so a changed .env
    value is never half-applied. (load_dotenv doesn't override variables
    already set, so a restart is still needed to pick up .env edits.)
    """
    mode = (os.getenv("SEND_MODE") or "simulate").strip().lower()
    if mode not in SEND_MODES:
        raise SendConfigError(f"SEND_MODE must be one of {', '.join(SEND_MODES)}, not {mode!r}.")
    test_recipient = (os.getenv("TEST_RECIPIENT") or "").strip() or None
    if test_recipient and not EMAIL_RE.match(test_recipient):
        raise SendConfigError(f"TEST_RECIPIENT is not an email address: {test_recipient!r}.")
    allow = (os.getenv("LEO_ALLOW_REAL_SEND") or "").strip().lower() in ("1", "true", "yes")
    if mode == "n8n" and not test_recipient and not allow:
        # Fail closed: emailing real leads must be a deliberate choice.
        raise SendConfigError(
            "SEND_MODE=n8n with no TEST_RECIPIENT would email real leads. "
            "Set TEST_RECIPIENT to your own inbox, or LEO_ALLOW_REAL_SEND=1 to go live."
        )
    return SendConfig(mode=mode, test_recipient=test_recipient, allow_real_send=allow)


def outgoing_email(row: dict[str, Any], config: SendConfig) -> dict[str, Any]:
    """The email n8n sends, built only from the stored outbox row: the exact
    text a human approved. n8n just copies these fields into Gmail.

    `send` False means "don't email anything" (simulate mode); n8n's IF node
    checks it before the Gmail node.
    """
    intended = row["to_email"]
    # Subjects are one line. A line break in a header could add headers of
    # its own (header injection), so it's flattened, whatever its source.
    subject = " ".join(str(row["subject"]).split())
    to = intended
    if config.test_recipient:
        to = config.test_recipient
        # Your inbox shows which lead this would have gone to.
        subject = f"[TEST → {intended}] {subject}"
    return {
        "outbox_id": row["id"],
        "send": config.sends,
        "to": to,
        "intended_to": intended,
        "subject": subject,
        "body": row["body"],
        "test_mode": config.test_recipient is not None,
    }
