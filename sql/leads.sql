-- One row per inbound lead, written by db.py (via agent.py / server.py).
-- Run this once in the Supabase dashboard: SQL Editor -> New query -> Run.

create table if not exists public.leads (
    id             uuid primary key default gen_random_uuid(),
    created_at     timestamptz not null default now(),

    -- Exactly what the form provided, nothing more (SPEC: store no extra
    -- personal data).
    name           text not null,
    email          text not null,
    company        text not null,
    website        text not null,
    message        text not null,

    -- {summary, nothing_found, findings: [{claim, source_url}]}
    research       jsonb not null default '{}'::jsonb,
    -- {service_business: {met, reason}, mentions_pain: {...}, size_2_50: {...},
    --  online_presence: {...}, budget_or_timeline: {...}}
    criteria       jsonb not null default '{}'::jsonb,

    -- Computed in code (scoring.py), never by the model. The check
    -- constraints are a second line of defence: the database refuses a row
    -- that slipped past the Python checks with an impossible value.
    score          smallint not null check (score between 0 and 100),
    tier           text not null check (tier in ('hot', 'warm', 'cold')),

    draft_subject  text,
    draft_body     text,
    -- 'model' = drafted by the LLM (hot/warm); 'template' = fixed cold text.
    draft_source   text not null check (draft_source in ('model', 'template')),

    -- Why the research loop ended. Anything but 'complete' means the record
    -- holds only what was known when a limit was hit.
    stopped_reason text not null default 'complete'
                   check (stopped_reason in ('complete', 'tool_limit', 'time_limit', 'error')),

    -- 'closed' (v2): followup.py ended the conversation (no reply, or not a fit).
    status         text not null default 'pending_approval'
                   check (status in ('pending_approval', 'approved', 'rejected', 'closed')),
    approved_at    timestamptz,

    -- v2. What the agent decided after research. research_more is never
    -- final (the agent researches again, then decides), so it isn't allowed.
    next_action        text
                       check (next_action in ('draft_reply', 'ask_clarifying_question', 'disqualify')),
    next_action_reason text,
    -- The draft's self-review: {issues: [...], revised: bool} or {skipped: "time"}.
    self_review        jsonb,
    -- Set by the post-approval step when the first email goes to the outbox.
    last_contacted_at  timestamptz,
    -- When followup.py should look at this lead next. Empty = never.
    follow_up_at       timestamptz,
    -- The cap of 2 follow-ups, enforced in code and again here.
    follow_up_count    smallint not null default 0 check (follow_up_count between 0 and 2),
    -- Set by `py approve.py <id> --replied`. A lead that replied gets no follow-ups.
    replied_at         timestamptz,
    closed_reason      text
);

-- Speeds up the common query "leads waiting for approval, newest first".
create index if not exists leads_status_created_idx
    on public.leads (status, created_at desc);

-- Speeds up followup.py's "approved, no reply, follow_up_at has passed".
create index if not exists leads_followup_due_idx
    on public.leads (follow_up_at)
    where status = 'approved' and replied_at is null;

-- Row Level Security (RLS): with RLS on and no policies, the public
-- publishable/anon key can't read or write this table at all. Only the secret
-- key, which bypasses RLS, can. Same setup as agent_runs.
alter table public.leads enable row level security;

-- v2/v3. The outbox: one row per email L.E.O. sends. With SEND_MODE=n8n,
-- approval marks a row 'approved' and n8n's confirmation after Gmail sends it
-- marks it 'sent' (sent_to = where it really went). With SEND_MODE=simulate
-- nothing is emailed and approval marks it 'sent' at once.
-- An existing database gets the same changes from sql/v2.sql and sql/v3.sql.
create table if not exists public.outbox (
    id          uuid primary key default gen_random_uuid(),
    created_at  timestamptz not null default now(),
    -- on delete cascade: deleting a lead (only the tests do that) removes its emails too.
    lead_id     uuid not null references public.leads(id) on delete cascade,
    -- 0 = the first reply, 1 and 2 = follow-ups.
    sequence    smallint not null check (sequence between 0 and 2),
    to_email    text not null,
    subject     text not null,
    body        text not null,
    status      text not null default 'pending_approval'
                constraint outbox_status_check
                check (status in ('pending_approval', 'approved', 'sent', 'rejected')),
    approved_at timestamptz,
    sent_at     timestamptz,
    -- v3: the address n8n really sent to (your inbox while testing).
    -- Empty on a 'sent' row = a simulated send.
    sent_to     text,
    -- One email per lead and sequence number, so re-running a step can never
    -- "send" the same email twice.
    unique (lead_id, sequence),
    -- A row can only be 'sent' if a human approved it, and records when.
    check (status <> 'sent' or (approved_at is not null and sent_at is not null)),
    -- v3: an 'approved' row (handed to n8n, not yet confirmed) records when.
    constraint outbox_approved_check check (status <> 'approved' or approved_at is not null)
);

create index if not exists outbox_status_created_idx
    on public.outbox (status, created_at desc);

alter table public.outbox enable row level security;
