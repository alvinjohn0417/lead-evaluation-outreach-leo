"""server.py: auth, validation and error mapping.

The main tests run the app in-process with FastAPI's TestClient and replace
run_lead with a stub, so they cost nothing and need no network.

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

import server
from db import DbError, get_lead
from tests.support import TEST_MARKER, delete_lead, supabase_configured

KEY = "test-key-not-a-secret"
LEAD = {
    "name": "Ana Lim",
    "email": "ana@example.com",
    "company": f"{TEST_MARKER} API Dental (delete me)",
    "website": "https://api-test-dental-example.com",
    "message": "We miss patient calls after hours and follow-ups are manual.",
}
STUB_RESULT: dict[str, Any] = {
    "lead_id": "11111111-1111-1111-1111-111111111111", "score": 50, "tier": "warm",
    "next_action": "draft_reply", "status": "pending_approval", "stopped_reason": "complete", "draft_body": "not returned",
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

    def test_valid_lead_is_201_with_summary_only(self) -> None:
        resp = self.post(LEAD)
        self.assertEqual(resp.status_code, 201)
        # The response carries the summary; the draft stays in the database.
        self.assertEqual(resp.json(), {k: STUB_RESULT[k] for k in ("lead_id", "score", "tier", "next_action", "status", "stopped_reason")})
        self.run_lead.assert_called_once_with(LEAD, save=True)

    def test_save_failure_is_502(self) -> None:
        self.run_lead.side_effect = DbError("Supabase 500: simulated outage")
        resp = self.post(LEAD)
        self.assertEqual(resp.status_code, 502)
        self.assertIn("simulated outage", resp.json()["detail"])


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
