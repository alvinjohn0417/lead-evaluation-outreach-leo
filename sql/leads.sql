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

    status         text not null default 'pending_approval'
                   check (status in ('pending_approval', 'approved', 'rejected')),
    approved_at    timestamptz
);

-- Speeds up the common query "leads waiting for approval, newest first".
create index if not exists leads_status_created_idx
    on public.leads (status, created_at desc);

-- Row Level Security (RLS): with RLS on and no policies, the public
-- publishable/anon key can't read or write this table at all. Only the secret
-- key, which bypasses RLS, can. Same setup as agent_runs.
alter table public.leads enable row level security;
