"""summaries.py: the Telegram approval text stays within Telegram's limits. Offline."""

from __future__ import annotations

import unittest

from summaries import MAX_TEXT_CHARS, approval_summary, approval_text, follow_up_text, telegram_escape

LEAD = {"company": "Bloom Nail Bar", "name": "Rosa", "tier": "hot", "score": 85,
        "next_action": "draft_reply", "next_action_reason": "Clear pain.", "message": "DMs get lost.",
        "draft_subject": "Your bookings", "draft_body": "Hi Rosa.", "stopped_reason": "complete"}


class SummariesTest(unittest.TestCase):
    def test_long_text_is_cut_below_telegrams_limit(self) -> None:
        text = approval_text({**LEAD, "draft_body": "x" * 10_000})
        self.assertLessEqual(len(text), MAX_TEXT_CHARS)
        self.assertLess(MAX_TEXT_CHARS, 4096)
        self.assertIn("[cut: full text in the API response]", text)

    def test_early_stop_is_flagged(self) -> None:
        self.assertNotIn("stopped early", approval_text(LEAD))
        self.assertIn("stopped early (time)", approval_text({**LEAD, "stopped_reason": "time"}))

    def test_telegram_text_escapes_markdown(self) -> None:
        self.assertEqual(telegram_escape("a_b *c* [d] `e`"), r"a\_b \*c\* \[d] \`e\`")
        summary = approval_summary({**LEAD, "company": "Rosa_Nails *", "status": "pending_approval"})
        self.assertIn("Rosa_Nails *", summary["approval_text"])
        self.assertIn(r"Rosa\_Nails \*", summary["telegram_text"])

    def test_follow_up_text(self) -> None:
        text = follow_up_text({"sequence": 2, "subject": "Still there?", "body": "Hi again."}, LEAD)
        for part in ("Follow-up #2 for Bloom Nail Bar", "DMs get lost.", "Subject: Still there?", "Hi again."):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
