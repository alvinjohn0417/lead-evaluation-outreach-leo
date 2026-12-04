"""sending.py: SEND_MODE, TEST_RECIPIENT and the fail-closed rule. Offline."""

from __future__ import annotations

import os
import unittest
from unittest import mock

from sending import SendConfig, SendConfigError, outgoing_email, send_config

ROW = {"id": "o-1", "to_email": "ana@example.com", "subject": "Missed calls", "body": "Hi Ana"}


def env(**values: str) -> mock._patch:  # type: ignore[type-arg]
    """Exactly these send settings, whatever is in .env."""
    clean = {"SEND_MODE": "", "TEST_RECIPIENT": "", "LEO_ALLOW_REAL_SEND": "", **values}
    return mock.patch.dict(os.environ, clean)


class SendConfigTest(unittest.TestCase):
    def test_default_is_simulate(self) -> None:
        with env():
            config = send_config()
        self.assertEqual((config.mode, config.sends, config.status_on_approval), ("simulate", False, "sent"))

    def test_n8n_with_test_recipient(self) -> None:
        with env(SEND_MODE="n8n", TEST_RECIPIENT="me@example.com"):
            config = send_config()
        self.assertEqual((config.sends, config.status_on_approval), (True, "approved"))
        self.assertEqual(config.test_recipient, "me@example.com")

    def test_n8n_without_test_recipient_fails_closed(self) -> None:
        with env(SEND_MODE="n8n"), self.assertRaises(SendConfigError) as raised:
            send_config()
        self.assertIn("LEO_ALLOW_REAL_SEND", str(raised.exception))
        with env(SEND_MODE="n8n", LEO_ALLOW_REAL_SEND="0"), self.assertRaises(SendConfigError):
            send_config()

    def test_going_live_is_explicit(self) -> None:
        with env(SEND_MODE="n8n", LEO_ALLOW_REAL_SEND="1"):
            config = send_config()
        self.assertEqual((config.sends, config.test_recipient), (True, None))

    def test_bad_values(self) -> None:
        for values in ({"SEND_MODE": "smtp"}, {"TEST_RECIPIENT": "not-an-email"}):
            with env(**values), self.assertRaises(SendConfigError):
                send_config()


class OutgoingEmailTest(unittest.TestCase):
    def test_test_recipient_gets_it_with_the_lead_in_the_subject(self) -> None:
        email = outgoing_email(ROW, SendConfig("n8n", "me@example.com", False))
        self.assertEqual(email, {
            "outbox_id": "o-1", "send": True, "to": "me@example.com", "intended_to": "ana@example.com",
            "subject": "[TEST → ana@example.com] Missed calls", "body": "Hi Ana", "test_mode": True,
        })

    def test_live_goes_to_the_lead(self) -> None:
        email = outgoing_email(ROW, SendConfig("n8n", None, True))
        self.assertEqual((email["to"], email["subject"], email["test_mode"]), ("ana@example.com", "Missed calls", False))

    def test_simulate_sends_nothing(self) -> None:
        self.assertFalse(outgoing_email(ROW, SendConfig("simulate", None, False))["send"])

    def test_subject_is_one_line(self) -> None:
        row = {**ROW, "subject": "Hi\r\nBcc: evil@example.com"}
        email = outgoing_email(row, SendConfig("n8n", None, True))
        self.assertEqual(email["subject"], "Hi Bcc: evil@example.com")


if __name__ == "__main__":
    unittest.main()
