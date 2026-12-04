"""server.py: auth, validation, error mapping and the v3 approval endpoints.

The main tests run the app in-process with FastAPI's TestClient and replace
run_lead with a stub, so they cost nothing and need no network.

The approval tests (ApprovalApiTest and below) swap the database for
store.memory_store, which follows the database's rules, and run the REAL
decisions, outreach and follow-up code. The model is either scripted or made
to fail (outreach then completes with code defaults), so they're offline and
free, and a 409 in them is the real guardrail refusing, not a mock.

LiveServerTest starts a real uvicorn server and sends one real lead (model,
search and a Supabase row, which it deletes). It costs about $0.002, so it
only runs when LEO_LIVE_TESTS=1 is set.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from typing import Any
from unittest import mock

import httpx
from fastapi.testclient import TestClient

import followup
import outreach
import server
from db import DbError, get_lead
from store import Store, memory_store
from tests.support import TEST_MARKER, delete_lead, supabase_configured
from tests.test_followup import send as follow_up_send
from tests.test_next_action import Script

KEY = "test-key-not-a-secret"
LEAD = {
    "name": "Ana Lim",
    "email": "ana@example.com",
    "company": f"{TEST_MARKER} API Dental (delete me)",
    "website": "https://api-test-dental-example.com",
    "message": "We miss patient calls after hours and follow-ups are manual.",
}
STUB_RESULT: dict[str, Any] = {
    "lead": {k: v for k, v in LEAD.items()},
    "lead_id": "11111111-1111-1111-1111-111111111111", "score": 50, "tier": "warm",
    "next_action": "draft_reply", "next_action_reason": "Clear pain, decent fit.",
    "draft_subject": "After-hours calls", "draft_body": "Hi Ana, the draft.",
    "status": "pending_approval", "stopped_reason": "complete",
    "research": {"findings": []}, "tool_calls": [],
}


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        # The tests use their own key, whatever is in .env.
        env = mock.patch.dict(os.environ, {"LEO_API_KEY": KEY})
        env.start()
        self.addCleanup(env.stop)
        run_lead = mock.patch.object(server, "run_lead", return_value=STUB_RESULT)
        self.run_lead = run_lead.start()
        self.addCleanup(run_lead.stop)
        self.client = TestClient(server.app)

    def post(self, body: Any, key: str | None = KEY) -> httpx.Response:
        headers = {"X-API-Key": key} if key is not None else {}
        return self.client.post("/leads", json=body, headers=headers)

    def test_health_needs_no_key(self) -> None:
        resp = self.client.get("/health")
        self.assertEqual((resp.status_code, resp.json()), (200, {"status": "ok"}))

    def test_missing_or_wrong_key_is_401(self) -> None:
        self.assertEqual(self.post(LEAD, key=None).status_code, 401)
        self.assertEqual(self.post(LEAD, key="wrong").status_code, 401)
        self.run_lead.assert_not_called()  # no key, no spending

    def test_no_key_configured_is_503(self) -> None:
        with mock.patch.dict(os.environ, {"LEO_API_KEY": ""}):
            self.assertEqual(self.post(LEAD).status_code, 503)
        self.run_lead.assert_not_called()

    def test_bad_input_is_422_without_running_the_agent(self) -> None:
        for body in ({**LEAD, "email": "nope"}, {**LEAD, "website": "ftp://x.com"}, ["not", "a", "lead"]):
            resp = self.post(body)
            self.assertEqual(resp.status_code, 422, body)
        self.run_lead.assert_not_called()

    def test_valid_lead_is_201_with_the_approval_summary(self) -> None:
        resp = self.post(LEAD)
        self.assertEqual(resp.status_code, 201)
        body = resp.json()
        # v3: everything n8n needs for the Telegram message, in one response.
        for key in ("lead_id", "score", "tier", "next_action", "next_action_reason", "status",
                    "stopped_reason", "draft_subject", "draft_body"):
            self.assertEqual(body[key], STUB_RESULT[key], key)
        self.assertEqual((body["company"], body["name"], body["approval_needed"]), (LEAD["company"], "Ana Lim", True))
        for text in (LEAD["company"], "WARM, score 50", "Clear pain", "After-hours calls", "Hi Ana, the draft."):
            self.assertIn(text, body["approval_text"])
        self.assertNotIn("research", body)  # the summary, not the whole run
        self.run_lead.assert_called_once_with(LEAD, save=True)

    def test_save_failure_is_502(self) -> None:
        self.run_lead.side_effect = DbError("Supabase 500: simulated outage")
        resp = self.post(LEAD)
        self.assertEqual(resp.status_code, 502)
        self.assertIn("simulated outage", resp.json()["detail"])


LEAD_ID = "22222222-2222-2222-2222-222222222222"
UNKNOWN_ID = "00000000-0000-0000-0000-000000000000"
N8N_TEST = {"SEND_MODE": "n8n", "TEST_RECIPIENT": "me@example.com", "LEO_ALLOW_REAL_SEND": ""}
SIMULATE = {"SEND_MODE": "simulate", "TEST_RECIPIENT": "", "LEO_ALLOW_REAL_SEND": ""}


def pending_lead(**overrides: Any) -> dict[str, Any]:
    """A `leads` row as the agent saves it, waiting for approval."""
    return {
        "id": LEAD_ID, "status": "pending_approval", "approved_at": None,
        "name": "Rosa Delgado", "email": "rosa@example.com", "company": "Bloom Nail Bar",
        "website": "https://bloom.example.com", "message": "Clients book by Instagram DM and we lose track.",
        "score": 85, "tier": "hot", "next_action": "draft_reply", "next_action_reason": "Clear pain.",
        "draft_subject": "Your Instagram bookings", "draft_body": "Hi Rosa, the approved text.",
        "stopped_reason": "complete", "last_contacted_at": None, "follow_up_at": None,
        "follow_up_count": 0, "replied_at": None, **overrides,
    }


class ApprovalApiTest(unittest.TestCase):
    """The v3 endpoints against memory_store and the real decision rules."""

    def setUp(self) -> None:
        self.env(N8N_TEST)
        os.environ["LEO_API_KEY"] = KEY  # restored by the env patch's cleanup
        self.store: Store = memory_store([pending_lead()])
        server.app.dependency_overrides[server.get_store] = lambda: self.store
        self.addCleanup(server.app.dependency_overrides.clear)
        # No real model calls and no run logs: outreach's model "fails", so
        # code completes the step with its defaults (write, log, 3 days).
        for target in (mock.patch.object(outreach, "call_llm", side_effect=RuntimeError("no model in tests")),
                       mock.patch.object(outreach, "log_run"), mock.patch.object(followup, "log_run")):
            target.start()
            self.addCleanup(target.stop)
        self.client = TestClient(server.app)

    def env(self, values: dict[str, str]) -> None:
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, method: str, path: str, key: str | None = KEY, **kwargs: Any) -> httpx.Response:
        headers = {"X-API-Key": key} if key is not None else {}
        return self.client.request(method, path, headers=headers, **kwargs)

    def add_follow_up(self) -> str:
        """Approve the lead, then put a follow-up email in the outbox as followup.py would."""
        self.store.set_status(LEAD_ID, "approved", "2026-12-01T09:00:00+00:00")
        outbox_id = self.store.insert_outbox({
            "lead_id": LEAD_ID, "sequence": 1, "to_email": "rosa@example.com",
            "subject": "Checking in", "body": "Hi Rosa, still a headache?",
        })
        assert outbox_id is not None
        return outbox_id

    # --- every endpoint ----------------------------------------------------------

    def endpoints(self) -> list[tuple[str, str]]:
        o = UNKNOWN_ID
        return [("GET", f"/leads/{LEAD_ID}"), ("POST", f"/leads/{LEAD_ID}/approve"),
                ("POST", f"/leads/{LEAD_ID}/reject"), ("POST", f"/leads/{LEAD_ID}/replied"),
                ("POST", "/followups/run"), ("GET", "/outbox/pending"), ("POST", f"/outbox/{o}/approve"),
                ("POST", f"/outbox/{o}/reject"), ("POST", f"/outbox/{o}/sent")]

    def test_every_endpoint_needs_the_key(self) -> None:
        for method, path in self.endpoints():
            for key in (None, "wrong"):
                resp = self.call(method, path, key=key, json={"sent_to": "me@example.com"})
                self.assertEqual(resp.status_code, 401, (method, path, key))
        lead = self.store.get_lead(LEAD_ID)
        assert lead is not None
        self.assertEqual(lead["status"], "pending_approval")  # nothing changed

    def test_unknown_and_malformed_ids_are_404(self) -> None:
        for bad in (UNKNOWN_ID, "not-a-uuid", "x&status=eq.approved"):
            for method, path in [("GET", f"/leads/{bad}"), ("POST", f"/leads/{bad}/approve"),
                                 ("POST", f"/leads/{bad}/reject"), ("POST", f"/leads/{bad}/replied"),
                                 ("POST", f"/outbox/{bad}/approve"), ("POST", f"/outbox/{bad}/reject"),
                                 ("POST", f"/outbox/{bad}/sent")]:
                resp = self.call(method, path, json={"sent_to": "me@example.com"})
                self.assertEqual(resp.status_code, 404, (method, path))

    # --- leads ----------------------------------------------------------------------

    def test_get_lead(self) -> None:
        body = self.call("GET", f"/leads/{LEAD_ID}").json()
        self.assertEqual((body["company"], body["tier"], body["status"]), ("Bloom Nail Bar", "hot", "pending_approval"))
        self.assertTrue(body["approval_needed"])
        self.assertIn("Hi Rosa, the approved text.", body["approval_text"])

    def test_approve_returns_the_email_once(self) -> None:
        resp = self.call("POST", f"/leads/{LEAD_ID}/approve")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        email = body["email"]
        # The approved text, to the test inbox, with the lead's address in the subject.
        self.assertEqual((email["to"], email["intended_to"], email["send"]), ("me@example.com", "rosa@example.com", True))
        self.assertEqual(email["subject"], "[TEST → rosa@example.com] Your Instagram bookings")
        self.assertEqual(email["body"], "Hi Rosa, the approved text.")
        self.assertIsNotNone(body["follow_up_at"])
        [row] = self.store.list_outbox(LEAD_ID)
        self.assertEqual((row["id"], row["status"], row["sent_at"]), (email["outbox_id"], "approved", None))

        for path in (f"/leads/{LEAD_ID}/approve", f"/leads/{LEAD_ID}/reject"):
            again = self.call("POST", path)
            self.assertEqual(again.status_code, 409)
            self.assertIn("already approved", again.json()["detail"])
            self.assertNotIn("email", again.json())
        self.assertEqual(len(self.store.list_outbox(LEAD_ID)), 1)  # never a second email

    def test_approve_in_simulate_mode_sends_nothing(self) -> None:
        self.env(SIMULATE)
        email = self.call("POST", f"/leads/{LEAD_ID}/approve").json()["email"]
        self.assertEqual((email["send"], email["to"]), (False, "rosa@example.com"))
        [row] = self.store.list_outbox(LEAD_ID)
        self.assertEqual(row["status"], "sent")

    def test_unsafe_send_settings_refuse_before_any_change(self) -> None:
        self.env({"SEND_MODE": "n8n", "TEST_RECIPIENT": "", "LEO_ALLOW_REAL_SEND": ""})
        resp = self.call("POST", f"/leads/{LEAD_ID}/approve")
        self.assertEqual(resp.status_code, 503)
        self.assertIn("LEO_ALLOW_REAL_SEND", resp.json()["detail"])
        lead = self.store.get_lead(LEAD_ID)
        assert lead is not None
        self.assertEqual(lead["status"], "pending_approval")
        self.assertEqual(self.call("POST", f"/leads/{LEAD_ID}/reject").status_code, 200)  # rejecting still works

    def test_post_approval_failure_keeps_the_approval(self) -> None:
        def outage(*_args: Any, **_kwargs: Any) -> Any:
            raise DbError("simulated outage")
        self.store.insert_outbox = outage
        body = self.call("POST", f"/leads/{LEAD_ID}/approve").json()
        self.assertEqual((body["status"], body["email"]), ("approved", None))
        self.assertIn("py outreach.py", body["post_approval_error"])

    def test_reject_then_no_approval(self) -> None:
        resp = self.call("POST", f"/leads/{LEAD_ID}/reject")
        self.assertEqual((resp.status_code, resp.json()["status"]), (200, "rejected"))
        self.assertEqual(self.call("POST", f"/leads/{LEAD_ID}/approve").status_code, 409)
        self.assertEqual(self.store.list_outbox(LEAD_ID), [])

    def test_replied(self) -> None:
        self.assertEqual(self.call("POST", f"/leads/{LEAD_ID}/replied").status_code, 409)  # never emailed
        self.call("POST", f"/leads/{LEAD_ID}/approve")
        resp = self.call("POST", f"/leads/{LEAD_ID}/replied")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIsNotNone(resp.json()["replied_at"])
        self.assertEqual(self.call("POST", f"/leads/{LEAD_ID}/replied").status_code, 409)

    def test_database_failure_is_502(self) -> None:
        def outage(_lead_id: str) -> Any:
            raise DbError("simulated outage")
        self.store.get_lead = outage
        resp = self.call("GET", f"/leads/{LEAD_ID}")
        self.assertEqual(resp.status_code, 502)
        self.assertIn("simulated outage", resp.json()["detail"])

    # --- follow-ups and the outbox -----------------------------------------------------

    def test_unconfirmed_first_email_blocks_follow_ups(self) -> None:
        self.call("POST", f"/leads/{LEAD_ID}/approve")  # n8n never confirms the send
        self.store.set_follow_up(LEAD_ID, "2026-01-01T00:00:00+00:00")
        with mock.patch.object(followup, "call_llm", Script()):  # no model call allowed
            body = self.call("POST", "/followups/run").json()
        self.assertEqual((body["actions"], body["pending"]), ({"skip": 1}, []))

    def test_followups_run_returns_new_drafts(self) -> None:
        email = self.call("POST", f"/leads/{LEAD_ID}/approve").json()["email"]
        self.call("POST", f"/outbox/{email['outbox_id']}/sent", json={"sent_to": email["to"]})
        self.store.set_follow_up(LEAD_ID, "2026-01-01T00:00:00+00:00")  # long overdue
        with mock.patch.object(followup, "call_llm", Script(follow_up_send())):
            resp = self.call("POST", "/followups/run")
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual((body["due"], body["actions"], body["errors"]), (1, {"send": 1}, []))
        [item] = body["pending"]
        self.assertEqual((item["lead_id"], item["sequence"], item["status"]), (LEAD_ID, 1, "pending_approval"))
        self.assertIn("Follow-up #1 for Bloom Nail Bar", item["approval_text"])
        # Run again: the follow-up awaits approval, so the lead is skipped
        # without a model call, and nothing new is returned.
        self.store.set_follow_up(LEAD_ID, "2026-01-01T00:00:00+00:00")
        with mock.patch.object(followup, "call_llm", Script()):
            again = self.call("POST", "/followups/run").json()
        self.assertEqual(again["pending"], [])

    def test_outbox_pending_lists_both_kinds(self) -> None:
        outbox_id = self.add_follow_up()
        body = self.call("GET", "/outbox/pending").json()
        self.assertEqual([o["outbox_id"] for o in body["pending_approval"]], [outbox_id])
        self.assertEqual(body["awaiting_send"], [])
        self.call("POST", f"/outbox/{outbox_id}/approve")
        body = self.call("GET", "/outbox/pending").json()
        self.assertEqual((body["pending_approval"], [o["outbox_id"] for o in body["awaiting_send"]]), ([], [outbox_id]))

    def test_outbox_approve_then_confirm_sent_once(self) -> None:
        outbox_id = self.add_follow_up()
        # Not approved yet: there's nothing to confirm.
        self.assertEqual(self.call("POST", f"/outbox/{outbox_id}/sent", json={"sent_to": "me@example.com"}).status_code, 409)

        resp = self.call("POST", f"/outbox/{outbox_id}/approve")
        self.assertEqual(resp.status_code, 200, resp.text)
        email = resp.json()["email"]
        self.assertEqual((resp.json()["status"], email["to"], email["body"]), ("approved", "me@example.com", "Hi Rosa, still a headache?"))
        again = self.call("POST", f"/outbox/{outbox_id}/approve")
        self.assertEqual(again.status_code, 409)
        self.assertNotIn("email", again.json())

        sent = self.call("POST", f"/outbox/{outbox_id}/sent", json={"sent_to": email["to"]})
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual((sent.json()["status"], sent.json()["sent_to"]), ("sent", "me@example.com"))
        self.assertIsNotNone(sent.json()["sent_at"])
        self.assertEqual(self.call("POST", f"/outbox/{outbox_id}/sent", json={"sent_to": "me@example.com"}).status_code, 409)

    def test_confirm_needs_a_valid_address(self) -> None:
        outbox_id = self.add_follow_up()
        self.call("POST", f"/outbox/{outbox_id}/approve")
        for body in ({}, {"sent_to": "nope"}):
            self.assertEqual(self.call("POST", f"/outbox/{outbox_id}/sent", json=body).status_code, 422)
        row = self.store.get_outbox(outbox_id)
        assert row is not None
        self.assertEqual(row["status"], "approved")

    def test_no_follow_up_after_a_reply(self) -> None:
        outbox_id = self.add_follow_up()
        self.store.record_reply(LEAD_ID, "2026-12-03T10:00:00+00:00")
        resp = self.call("POST", f"/outbox/{outbox_id}/approve")
        self.assertEqual(resp.status_code, 409)
        self.assertIn("replied", resp.json()["detail"])
        resp = self.call("POST", f"/outbox/{outbox_id}/reject")
        self.assertEqual((resp.status_code, resp.json()["status"]), (200, "rejected"))
        self.assertEqual(self.call("POST", f"/outbox/{outbox_id}/sent", json={"sent_to": "me@example.com"}).status_code, 409)


@unittest.skipUnless(os.getenv("LEO_LIVE_TESTS") == "1", "set LEO_LIVE_TESTS=1 to run (costs ~$0.002)")
@unittest.skipUnless(supabase_configured(), "SUPABASE_URL / SUPABASE_KEY not set")
class LiveServerTest(unittest.TestCase):
    PORT = 8765  # not 8000, so it doesn't clash with a server you have running

    def test_real_lead_end_to_end(self) -> None:
        env = {**os.environ, "LEO_API_KEY": KEY}
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "server:app", "--port", str(self.PORT), "--log-level", "warning"],
            env=env,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.terminate)
        base = f"http://127.0.0.1:{self.PORT}"
        self._wait_until_up(base)

        resp = httpx.post(base + "/leads", json=LEAD, headers={"X-API-Key": KEY}, timeout=90)
        self.assertEqual(resp.status_code, 201, resp.text)
        lead_id = resp.json()["lead_id"]
        self.addCleanup(delete_lead, lead_id)

        row = get_lead(lead_id)
        assert row is not None
        self.assertEqual(row["status"], "pending_approval")
        self.assertIn(row["tier"], ("hot", "warm", "cold"))
        self.assertEqual(resp.json()["next_action"], row["next_action"])

    def _wait_until_up(self, base: str) -> None:
        for _ in range(50):
            try:
                if httpx.get(base + "/health", timeout=1).status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.2)
        self.fail("server did not start")


if __name__ == "__main__":
    unittest.main()
