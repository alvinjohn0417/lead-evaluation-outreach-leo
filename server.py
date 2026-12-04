"""HTTP entry point: POST a lead from a web form, n8n or any script.

Run:   py -m uvicorn server:app --port 8000
Test:  curl -X POST localhost:8000/leads -H "X-API-Key: ..." \
         -H "Content-Type: application/json" -d @leads/sample.json

Every request runs the full agent (model calls, searches) and saves the
lead, so it costs money: callers must send the shared secret LEO_API_KEY.
"""

from __future__ import annotations

import os
import secrets
from typing import Any

from dotenv import load_dotenv
from fastapi import Body, FastAPI, Header, HTTPException

from agent import run_lead
from db import DbError
from lead import LeadValidationError, validate_lead

load_dotenv()

app = FastAPI(title="L.E.O.", description="Lead Evaluation & Outreach")


@app.get("/health")
def health() -> dict[str, str]:
    """For uptime checks: no auth, no cost."""
    return {"status": "ok"}


# A plain `def`, not `async def`: FastAPI then runs it in a worker thread.
# A lead takes 10-60 s of blocking calls; in an async function that would
# freeze the whole server, so no other request could be answered meanwhile.
@app.post("/leads", status_code=201)
def create_lead(
    payload: Any = Body(...),
    # FastAPI maps the parameter x_api_key to the header "X-API-Key".
    x_api_key: str | None = Header(default=None),
) -> dict[str, Any]:
    check_api_key(x_api_key)
    try:
        # Validate here too, so bad input gets a 422 without any model call.
        validate_lead(payload)
    except LeadValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    try:
        result = run_lead(payload, save=True)
    except DbError as e:
        # 502 Bad Gateway: we did our part, but the database behind us failed.
        raise HTTPException(status_code=502, detail=f"Could not save the lead: {e}") from e
    return {
        "lead_id": result["lead_id"],
        "score": result["score"],
        "tier": result["tier"],
        # v2: what the agent decided to do (draft_reply, ask_clarifying_question
        # or disqualify), so a caller like n8n can route on it.
        "next_action": result["next_action"],
        "status": result["status"],
        "stopped_reason": result["stopped_reason"],
    }


def check_api_key(given: str | None) -> None:
    """Raise 401 unless the X-API-Key header matches LEO_API_KEY."""
    expected = os.getenv("LEO_API_KEY", "")
    if not expected:
        # Refuse everything rather than run open to the internet.
        raise HTTPException(status_code=503, detail="Server has no LEO_API_KEY set.")
    # compare_digest takes the same time whether the first or the last
    # character differs, so response timing can't reveal the key bit by bit.
    if not given or not secrets.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Missing or wrong X-API-Key.")
