"""HTTP entry point: leads in, human decisions in, approved emails out.

Run:   py -m uvicorn server:app --host 127.0.0.1 --port 8000
Test:  curl -X POST localhost:8000/leads -H "X-API-Key: ..." \
         -H "Content-Type: application/json" -d @leads/sample.json

Every endpoint except /health needs the shared secret LEO_API_KEY in the
X-API-Key header: running a lead costs money, and the approval endpoints
decide what gets emailed. Keep the server on 127.0.0.1: only n8n, on the
same machine, calls it. The Cloudflare tunnel exposes n8n, not this.

v3 endpoints (used by the n8n workflows in n8n/, see docs/LIVE_SETUP.md):
  GET  /leads/{id}              the approval summary
  POST /leads/{id}/approve      approve the first email; returns it for n8n to send
  POST /leads/{id}/reject
  POST /leads/{id}/replied      the lead answered: stop follow-ups
  POST /followups/run           run the follow-up agent; returns new drafts to approve
  GET  /outbox/pending          follow-ups awaiting approval, and approved emails not yet confirmed sent
  POST /outbox/{id}/approve     approve a follow-up; returns it for n8n to send
  POST /outbox/{id}/reject
  POST /outbox/{id}/sent        n8n confirms Gmail sent an approved email

The rules behind each decision live in decisions.py, shared with approve.py,
so the API and the terminal can never disagree about what's allowed.
Deciding twice is a 409 and never returns the email a second time, so n8n
can't send it twice.
"""

from __future__ import annotations

import os
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any

from dotenv import load_dotenv
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from agent import run_lead
from db import DbError
from decisions import (
    NOT_FOUND, Outcome, confirm_sent, decide_lead, decide_outbox_email, record_replied,
)
from followup import run_followups
from lead import EMAIL_RE, LeadValidationError, validate_lead
from outreach import run_post_approval
from sending import SendConfig, SendConfigError, outgoing_email, send_config
from store import Store, db_store
from summaries import approval_summary, follow_up_summary

load_dotenv()

app = FastAPI(title="L.E.O.", description="Lead Evaluation & Outreach")


# --- Shared pieces ---------------------------------------------------------------------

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


def require_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """The key check as a FastAPI dependency. Listed in each route's
    `dependencies`, it runs before the route itself, so no route can forget it.
    (FastAPI maps the parameter x_api_key to the header "X-API-Key".)"""
    check_api_key(x_api_key)


def get_store() -> Store:
    """The database the endpoints use. A dependency so the tests can swap in
    store.memory_store (app.dependency_overrides) and run offline."""
    return db_store()


AUTH = [Depends(require_api_key)]


@app.exception_handler(DbError)
def db_error(_request: Request, exc: DbError) -> JSONResponse:
    # 502 Bad Gateway: we did our part, but the database behind us failed.
    return JSONResponse(status_code=502, content={"detail": f"Database error: {exc}"})


@app.exception_handler(SendConfigError)
def send_config_error(_request: Request, exc: SendConfigError) -> JSONResponse:
    # 503: the server is set up unsafely; nothing was changed.
    return JSONResponse(status_code=503, content={"detail": f"Send settings: {exc}"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _id(value: str) -> str:
    """A path id that isn't a UUID can't exist: 404, before any database call."""
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise HTTPException(status_code=404, detail=f"Not a valid id: {value!r}") from None


def _ok_or_raise(outcome: Outcome) -> Outcome:
    """404 if the thing doesn't exist, 409 if its state doesn't allow this
    decision (already decided, or a rule like "the lead replied")."""
    if outcome.ok:
        return outcome
    raise HTTPException(status_code=404 if outcome.code == NOT_FOUND else 409, detail=outcome.message)


def _approval_config() -> SendConfig:
    """Read the send settings BEFORE an approval changes anything. Unsafe
    settings raise SendConfigError (503), so a lead is never left approved
    with no email to send."""
    return send_config()


# --- Health and intake ---------------------------------------------------------------------

@app.get("/health")
def health() -> dict[str, str]:
    """For uptime checks: no auth, no cost."""
    return {"status": "ok"}


# A plain `def`, not `async def`: FastAPI then runs it in a worker thread.
# A lead takes 10-60 s of blocking calls; in an async function that would
# freeze the whole server, so no other request could be answered meanwhile.
# (The same goes for every endpoint below that calls a model.)
@app.post("/leads", status_code=201, dependencies=AUTH)
def create_lead(payload: Any = Body(...)) -> dict[str, Any]:
    try:
        # Validate here too, so bad input gets a 422 without any model call.
        validate_lead(payload)
    except LeadValidationError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    result = run_lead(payload, save=True)
    # v3: everything n8n needs for the Telegram approval message, so it
    # needs no second call. run_lead's result has the lead's form fields
    # under "lead"; flattened, it has the same fields as a `leads` row.
    row = {**(result.get("lead") or {}), **result, "id": result["lead_id"]}
    return approval_summary(row)


# --- A lead's first email ------------------------------------------------------------------

@app.get("/leads/{lead_id}", dependencies=AUTH)
def get_lead(lead_id: str, store: Store = Depends(get_store)) -> dict[str, Any]:
    lead = store.get_lead(_id(lead_id))
    if lead is None:
        raise HTTPException(status_code=404, detail=f"No lead with id {lead_id}.")
    return {
        **approval_summary(lead),
        "approved_at": lead.get("approved_at"),
        "last_contacted_at": lead.get("last_contacted_at"),
        "follow_up_at": lead.get("follow_up_at"),
        "follow_up_count": lead.get("follow_up_count"),
        "replied_at": lead.get("replied_at"),
        "closed_reason": lead.get("closed_reason"),
    }


@app.post("/leads/{lead_id}/approve", dependencies=AUTH)
def approve_lead(lead_id: str, store: Store = Depends(get_store)) -> dict[str, Any]:
    """Approve the first email. Returns it under "email" for n8n to send
    (if email.send is true), or "email": null with post_approval_error if the
    outbox step failed: the approval itself stands either way."""
    lead_id = _id(lead_id)
    config = _approval_config()
    _ok_or_raise(decide_lead(lead_id, True, store, _now()))
    result = run_post_approval(lead_id, store=store, outbox_status=config.status_on_approval)
    response: dict[str, Any] = {"lead_id": lead_id, "status": "approved", "email": None,
                                "follow_up_at": result.get("follow_up_at")}
    if result.get("error"):
        response["post_approval_error"] = (f"{result['error']} The lead is approved; retry the outbox "
                                           f"step with: py outreach.py {lead_id}")
        return response
    # Only a row created by THIS approval is handed out. The lead was pending
    # until a moment ago, so that's always the case; checking anyway means
    # no path can return an email that was already handed to n8n.
    row = store.get_outbox(result["outbox_id"]) if result.get("outbox_new") and result.get("outbox_id") else None
    if row is not None:
        response["email"] = outgoing_email(row, config)
    return response


@app.post("/leads/{lead_id}/reject", dependencies=AUTH)
def reject_lead(lead_id: str, store: Store = Depends(get_store)) -> dict[str, Any]:
    lead_id = _id(lead_id)
    _ok_or_raise(decide_lead(lead_id, False, store, _now()))
    return {"lead_id": lead_id, "status": "rejected"}


@app.post("/leads/{lead_id}/replied", dependencies=AUTH)
def lead_replied(lead_id: str, store: Store = Depends(get_store)) -> dict[str, Any]:
    lead_id = _id(lead_id)
    outcome = _ok_or_raise(record_replied(lead_id, store, _now()))
    return {"lead_id": lead_id, "replied_at": outcome.data["replied_at"]}


# --- Follow-ups ---------------------------------------------------------------------------

@app.post("/followups/run", dependencies=AUTH)
def followups_run(store: Store = Depends(get_store)) -> dict[str, Any]:
    """Run the follow-up agent over every due lead. New follow-up emails come
    back under "pending", each with its Telegram approval text. Safe to call
    twice: a lead with an email awaiting approval is skipped."""
    results = run_followups(store=store)
    pending = []
    for r in results:
        if r.get("outbox_new") and r.get("outbox_id"):
            email = store.get_outbox(r["outbox_id"])
            lead = store.get_lead(r["lead_id"])
            if email and lead:
                pending.append(follow_up_summary(email, lead))
    counts: dict[str, int] = {}
    for r in results:
        counts[r.get("action", "error")] = counts.get(r.get("action", "error"), 0) + 1
    errors = [{"lead_id": r["lead_id"], "error": r["error"]} for r in results if r.get("error")]
    return {"due": len(results), "actions": counts, "pending": pending, "errors": errors}


# --- The outbox ---------------------------------------------------------------------------

@app.get("/outbox/pending", dependencies=AUTH)
def outbox_pending(store: Store = Depends(get_store)) -> dict[str, Any]:
    """pending_approval: follow-ups waiting for a human (to re-send a lost
    Telegram prompt). awaiting_send: approved emails n8n never confirmed as
    sent: the Gmail send probably failed and needs a look."""
    def with_lead(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for row in rows:
            lead = store.get_lead(row["lead_id"]) or {}
            out.append(follow_up_summary(row, lead))
        return out
    return {"pending_approval": with_lead(store.list_pending_outbox()),
            "awaiting_send": with_lead(store.list_awaiting_send())}


@app.post("/outbox/{outbox_id}/approve", dependencies=AUTH)
def approve_outbox(outbox_id: str, store: Store = Depends(get_store)) -> dict[str, Any]:
    """Approve a follow-up. Returns it under "email" for n8n to send."""
    outbox_id = _id(outbox_id)
    config = _approval_config()
    outcome = _ok_or_raise(decide_outbox_email(outbox_id, True, store, _now(), config.status_on_approval))
    row = outcome.data["email"]
    return {"outbox_id": outbox_id, "lead_id": row["lead_id"], "status": row["status"],
            "email": outgoing_email(row, config)}


@app.post("/outbox/{outbox_id}/reject", dependencies=AUTH)
def reject_outbox(outbox_id: str, store: Store = Depends(get_store)) -> dict[str, Any]:
    outbox_id = _id(outbox_id)
    outcome = _ok_or_raise(decide_outbox_email(outbox_id, False, store, _now()))
    return {"outbox_id": outbox_id, "status": outcome.data["status"]}


class SentConfirmation(BaseModel):
    """The body of POST /outbox/{id}/sent: where Gmail really sent it (the
    "to" from the approval response, i.e. your inbox while testing)."""
    sent_to: str


@app.post("/outbox/{outbox_id}/sent", dependencies=AUTH)
def outbox_sent(outbox_id: str, body: SentConfirmation, store: Store = Depends(get_store)) -> dict[str, Any]:
    """n8n confirms the Gmail send. Only an 'approved' email can be
    confirmed, once: anything else is a 409 and changes nothing."""
    outbox_id = _id(outbox_id)
    if not EMAIL_RE.match(body.sent_to.strip()):
        raise HTTPException(status_code=422, detail=f"sent_to is not an email address: {body.sent_to!r}")
    outcome = _ok_or_raise(confirm_sent(outbox_id, body.sent_to.strip(), store, _now()))
    row = outcome.data["email"]
    return {"outbox_id": outbox_id, "status": row["status"], "sent_at": row["sent_at"], "sent_to": row["sent_to"]}
