-- One row per agent run, written by logger.py.
-- Run this once in the Supabase dashboard: SQL Editor -> New query -> Run.

create table if not exists public.agent_runs (
    id            uuid primary key default gen_random_uuid(),
    created_at    timestamptz not null default now(),
    agent_name    text not null,
    input         text,
    output        text,
    tool_calls    jsonb not null default '[]'::jsonb,  -- [{name, input, output}, ...]
    input_tokens  integer,
    output_tokens integer,
    cost_usd      numeric(10, 6),  -- up to 9999.999999 USD
    latency_ms    integer
);

-- Speeds up the common query "recent runs of agent X".
create index if not exists agent_runs_agent_created_idx
    on public.agent_runs (agent_name, created_at desc);

-- Row Level Security (RLS): with RLS on and no policies, the public "anon"
-- key can't read or write this table at all. Only the service-role key, which
-- bypasses RLS, can. That's why SUPABASE_KEY must be the service-role key
-- and must stay server-side in .env, never in a browser or a git commit.
alter table public.agent_runs enable row level security;
