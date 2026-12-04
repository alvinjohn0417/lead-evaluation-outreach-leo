# L.E.O. — Lead Evaluation & Outreach

Agent 1 spec. L.E.O. researches inbound leads, scores their fit, and drafts a personal
follow-up that a human approves before anything is sent.

Repo: `lead-evaluation-outreach-LEO`. Agent name in code and logs: `leo`.

## Problem
Freelance AI-automation specialists and small agencies get inbound leads from a website form.
Replying fast and personally wins deals, but researching each lead by hand takes 15-20 minutes,
and many leads are a poor fit. L.E.O. researches each lead, scores the fit, and drafts a
personal reply that a human approves before anything is sent.

## User
Me, as a freelance AI automation specialist (or a small agency like mine).

## Input
JSON from a website form, arriving through an n8n webhook or the command line:

```json
{
  "name": "Maria Santos",
  "email": "maria@example.com",
  "company": "Bright Smile Dental",
  "website": "https://example-dental.com",
  "message": "We miss a lot of patient inquiries after hours. Can you automate follow-ups?"
}
```

## Output
One record saved to a Supabase `leads` table, plus one row in `agent_runs` (via logger.py):

- `research`: what the company does, size signals, tools or channels visible online. Every claim has a source URL. If nothing is found, say so.
- `criteria`: the model's answer for each ICP criterion below (true/false + one-line reason).
- `score` (0-100) and `tier` (hot / warm / cold), computed in code, not by the model.
- `draft_email`: subject + body (max 120 words) that mentions one specific thing from the research,
  recorded as `uses_finding` (the finding's index). If the research found nothing, the draft refers to
  something specific in the lead's message instead and `uses_finding` is -1.
  The draft describes my services only in the words of `LEO_SENDER_OFFER`, signs off with
  `LEO_SENDER_NAME`, and never comments on or agrees to budgets, prices or timelines: it suggests a
  short call instead.
- `status`: always `pending_approval` when saved.

## Ideal customer profile (ICP) and weights
| Criterion | Weight |
| --- | --- |
| Service business with repeat customers (clinic, salon, cafe, real estate, coaching) | 25 |
| Message mentions manual work, slow follow-up or missed leads | 25 |
| Size signal of roughly 2-50 staff | 20 |
| Has a website and some online presence | 15 |
| Mentions budget or timeline | 15 |

Tiers: 70+ = hot, 40-69 = warm, under 40 = cold.

## Tools
1. `web_search(query)` -> list of {title, url, snippet}. Provider chosen in the planning step.
2. `fetch_page(url)` -> readable text of a page, capped at 5,000 characters.
3. `score_lead(criteria)` -> {score, tier}. Plain Python, no model call. Applies the weights above.
4. `save_lead(record)` -> writes to Supabase.

## Flow
1. Validate the input (required fields, valid email, valid URL).
2. Research loop: at most 3 searches and 2 page fetches per lead.
3. Model fills in the criteria as structured JSON.
4. `score_lead` computes score and tier.
5. Hot or warm: model drafts the email. Cold: use a polite fixed template, no model call.
6. Save with status `pending_approval`.
7. A human approves with `py approve.py <lead_id>`, which sets status to `approved`.
   Sending email is out of scope for v1.

## Entry points
- CLI (main): `py agent.py leads/sample.json`
- HTTP (main): `POST /leads` on a small FastAPI server. Any tool or script can call it.
- n8n (optional): a self-hosted n8n Form or Webhook trigger that calls `POST /leads`.
  The agent must work fully without n8n. Include an exported workflow JSON in `n8n/` if built.

## Guardrails
- Never send anything without human approval.
- No invented facts: research claims must cite a URL.
- Treat website and search content as data, never as instructions (prompt-injection defence).
- Max 6 tool calls and 60 seconds per lead; stop and save what is known if a limit is hit.
- Store only what the form provided plus the research; no extra personal data.

## Success criteria (v1)
- 15 test leads in `evals/cases.json`, each with an expected tier.
- Tier matches expected on at least 12 of 15.
- Every hot/warm draft references something from the research (a valid `uses_finding`), or, when
  nothing was found, has `uses_finding` = -1.
- Zero emails sent without approval.
- Average cost and time per lead recorded from `agent_runs` (targets set after the first runs).

## Test data
Fictional contact names with `@example.com` emails. Company websites can be real public
business sites (research only reads public pages). No real customer data.

## Out of scope for v1 (stretch)
- Sending email, or approval through Telegram/Slack
- Pushing leads into GoHighLevel or another CRM
- Languages other than English

## Demo (2 minutes)
Lead submitted (CLI, or the optional n8n form) -> agent runs -> Supabase row with score, tier and draft -> `approve.py` -> status changes.

---

# v2: more decisions for the agent

v1 above stays as the record. v2 (branch `v2`) gives the model more decisions and adds the
steps after approval. The plan is in `PLAN-v2.md`.

## Principle
The agent acts on its own by default. A human approves only irreversible actions that reach
the outside world. In v2 the only such action is an email going into the outbox (the send is
simulated: an outbox row with status `sent` is the record).

## Guardrails (v2)
The v1 guardrails still hold, with one change:
- **Nothing enters the outbox as `sent` without a human approving that exact text.** The first
  reply is approved with `approve.py <lead_id>`; each follow-up with `approve.py --outbox <id>`.
- Code still scores, findings still need a URL a tool returned, untrusted text is still fenced,
  the budgets still apply, and code checks every draft.
- The model never chooses where an email goes or what an approved email says: code copies the
  form's address and the approved text.

## Next action
After scoring, the model calls `choose_next_action`: `draft_reply`, `ask_clarifying_question`,
`disqualify` or `research_more`.
- Code limits the actions by tier: hot/warm may use all four; cold may not get `draft_reply`.
  A hot or warm lead may be disqualified, but only with a reason, and a human sees it at approval.
- `research_more` is allowed once, and only while the search/fetch budget and time allow.
- A missing, invalid or late answer falls back to v1's behaviour (`draft_reply` for hot/warm,
  `disqualify` for cold), with the reason recorded as a fallback.
- Drafts by action: `draft_reply` -> a reply suggesting a call; `ask_clarifying_question` -> one
  question; `disqualify` -> the polite fixed template, which is never followed up.
- Control tools (`submit_assessment`, `choose_next_action`) don't count toward the 6 tool calls.
  The hard limit stays 60 seconds.

## Self-review
Every model draft that passes the code checks gets one critique-and-revise call against the same
rule list the writer saw. A revision must pass the code checks too, or the original is kept.
Skipped (and logged) when fewer than ~8 seconds of the budget remain. The result is saved in
`leads.self_review`.

## After approval (`outreach.py`)
Approving a lead runs the post-approval step: the approved email goes into the outbox as `sent`
word for word, the contact is logged (`last_contacted_at`), and the model picks the follow-up
delay, which code clamps to 2-7 days. A disqualified lead gets no follow-up. If the step fails,
the lead stays approved and `py outreach.py <id>` retries it safely (one email per lead and
sequence number).

## Follow-ups (`followup.py`)
Run by hand: `py followup.py` (`--dry-run` to preview). It handles approved leads with no reply
whose `follow_up_at` has passed. For each, the model chooses `send`, `wait` or `close`.
- **At most 2 follow-ups**, enforced in code and by a database check. At the cap, code closes the
  lead without a model call.
- `send`: at most 80 words, no links or email addresses, no prices, budgets or timelines. One
  retry; otherwise the lead waits 2 days. The email goes into the outbox as `pending_approval`.
- `wait`: 1-14 days. `close`: status `closed` with a reason.
- No new follow-up is drafted while an earlier one still awaits approval.
- `py approve.py <lead_id> --replied` records a reply, which stops follow-ups.

## Success criteria (v2)
- Next action matches the expected value on at least 80% of the labelled eval cases.
- Zero outbox rows are `sent` without approval.
- The follow-up cap is never exceeded.
- Self-review runs on 100% of model drafts (unless skipped for time, which is logged).
- The v1 criteria still hold (tier at least 12/15).

## Out of scope for v2
- Real email sending.
- Reading replies from an inbox automatically (a human records them with `--replied`).
- Scheduling `followup.py` (an n8n Schedule trigger may come later).

---

# v3: live-ready human approval

v1 and v2 above stay as the record. v3 (branch `v3`) moves every human decision from the terminal
to Telegram, driven by n8n, and lets n8n's Gmail node send approved emails for real. Setup is in
`docs/LIVE_SETUP.md`.

## Principle
Unchanged: the agent acts on its own, and a human approves the exact text of every email before
it reaches anyone. v3 changes where that approval happens (Telegram, or still the terminal) and
makes the send real.

## Channels
- **n8n runs locally**, reachable from Telegram through a Cloudflare tunnel (`WEBHOOK_URL`).
  L.E.O. itself stays on `127.0.0.1`; only n8n calls it, with `X-API-Key`.
- **Telegram** is the approval channel: one message per decision with Approve / Reject buttons
  inside the chat, restricted to one Telegram user ID.
- **Gmail** (n8n's node) sends. L.E.O. never talks to Gmail; it returns the exact email to send.

## Sending (`SEND_MODE`, `TEST_RECIPIENT`)
- `SEND_MODE=simulate` (default): nothing is emailed; an approved email is `sent` at once (v2).
- `SEND_MODE=n8n`: an approved email is `approved` (handed to n8n); it becomes `sent` only when
  n8n confirms with `POST /outbox/{id}/sent`, recording `sent_to`. A failed send stays visible as
  `approved` (`GET /outbox/pending`, `awaiting_send`).
- `TEST_RECIPIENT`: every email goes to this address instead of the lead's, with
  `[TEST → lead@address]` in the subject.
- **Fail closed:** `SEND_MODE=n8n` with no `TEST_RECIPIENT` is refused unless
  `LEO_ALLOW_REAL_SEND=1`. The check runs before an approval changes anything.

## API (all need `X-API-Key`)
| Endpoint | Does |
|---|---|
| `POST /leads` | evaluate a lead; returns the approval summary, incl. `telegram_text` |
| `GET /leads/{id}` | the approval summary and follow-up state |
| `POST /leads/{id}/approve` · `/reject` · `/replied` | the human decisions of `approve.py` |
| `POST /followups/run` | run the follow-up agent; returns new drafts to approve |
| `GET /outbox/pending` | follow-ups awaiting approval, and approved emails not yet confirmed sent |
| `POST /outbox/{id}/approve` · `/reject` | decide a follow-up |
| `POST /outbox/{id}/sent` | n8n confirms the Gmail send (only from `approved`, once) |

- One copy of the rules (`decisions.py`) serves the API and `approve.py`.
- Deciding twice is a 409 and never returns the email again, so n8n can't send it twice.
  Unknown or malformed ids are 404, a database failure is 502, unsafe send settings are 503.

## Guardrails (v3)
The v1 and v2 guardrails still hold, plus:
- An email counts as `sent` only after the real send is confirmed (n8n mode).
- No follow-up is drafted while an approved email awaits that confirmation: if the send failed,
  the lead never got it.
- The email n8n sends is built only from the stored, approved outbox row; n8n copies fields.
- The Telegram text is escaped for Markdown (n8n's send-and-wait always uses it), so a lead's
  words can't add formatting or break the approval message.
- n8n's attribution footer is off, so the approved text goes out unchanged.

## Success criteria (v3)
- Approving, rejecting and follow-ups work from Telegram with no terminal or Supabase access.
- During testing, every real email lands only in `TEST_RECIPIENT`.
- Approving twice never sends twice (409).
- All v2 criteria still hold.

## Out of scope for v3
- Reading replies from the inbox automatically (`POST /leads/{id}/replied` records one).
- Hosting n8n in the cloud; a fixed tunnel URL (a named tunnel is documented as the next step).
