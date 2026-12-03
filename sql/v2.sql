-- L.E.O. v2 migration: next action, self-review, outbox and follow-ups.
-- Run this once in the Supabase dashboard: SQL Editor -> New query -> Run.
-- It is safe to run again: every step checks whether it was already done.
-- (A fresh install can run sql/leads.sql instead, which already includes all of this.)

-- --- New columns on leads -----------------------------------------------------
-- "add column if not exists" skips a column that's already there, together
-- with its check constraint, so a second run changes nothing.
alter table public.leads
    -- What the agent decided after research. research_more is never final
    -- (the agent researches again and then decides), so it isn't allowed here.
    add column if not exists next_action        text
        check (next_action in ('draft_reply', 'ask_clarifying_question', 'disqualify')),
    add column if not exists next_action_reason text,
    -- The draft's self-review: {issues: [...], revised: bool} or {skipped: "time"}.
    add column if not exists self_review        jsonb,
    -- Set by the post-approval step when the first email goes to the outbox.
    add column if not exists last_contacted_at  timestamptz,
    -- When followup.py should look at this lead next. Empty = never.
    add column if not exists follow_up_at       timestamptz,
    -- The cap of 2 follow-ups is enforced in code AND here, so a bug in the
    -- code can't push a lead past it.
    add column if not exists follow_up_count    smallint not null default 0
        check (follow_up_count between 0 and 2),
    -- Set by `py approve.py <id> --replied`. A lead that replied gets no follow-ups.
    add column if not exists replied_at         timestamptz,
    add column if not exists closed_reason      text;

-- --- status gains 'closed' ------------------------------------------------------
-- Postgres named v1's inline check "leads_status_check" (table_column_check).
-- Drop it and add the wider one under the same name.
alter table public.leads drop constraint if exists leads_status_check;
alter table public.leads add constraint leads_status_check
    check (status in ('pending_approval', 'approved', 'rejected', 'closed'));

-- Speeds up followup.py's question: "approved leads with no reply whose
-- follow_up_at has passed". A partial index only holds the rows that match
-- the WHERE, so it stays small.
create index if not exists leads_followup_due_idx
    on public.leads (follow_up_at)
    where status = 'approved' and replied_at is null;

-- --- Outbox: the simulated send ------------------------------------------------
-- One row per email L.E.O. would send. Nothing reads this table to send real
-- email; a row with status 'sent' is the record that it "went out".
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
                check (status in ('pending_approval', 'sent', 'rejected')),
    approved_at timestamptz,
    sent_at     timestamptz,
    -- At most one email per lead and sequence number, so re-running a step
    -- (e.g. after a crash) can never "send" the same email twice.
    unique (lead_id, sequence),
    -- The guardrail in the database: a row can only be 'sent' if a human
    -- approved it, and a 'sent' row always records when.
    check (status <> 'sent' or (approved_at is not null and sent_at is not null))
);

-- Speeds up "follow-ups waiting for approval, newest first".
create index if not exists outbox_status_created_idx
    on public.outbox (status, created_at desc);

-- Same setup as leads and agent_runs: RLS on with no policies, so only the
-- secret key (which bypasses RLS) can read or write the outbox.
alter table public.outbox enable row level security;
