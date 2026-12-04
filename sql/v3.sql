-- L.E.O. v3 migration: real sending through n8n (Gmail).
-- Run this once in the Supabase dashboard: SQL Editor -> New query -> Run.
-- Safe to run again: every step checks whether it was already done.
-- (A fresh install can run sql/leads.sql instead, which already includes this.)
--
-- Why: in v2 approving an email marked it 'sent' at once, because sending was
-- simulated. In v3 n8n's Gmail node sends it AFTER L.E.O. answers, and that
-- send can fail. So approval now marks the row 'approved' (handed to n8n),
-- and it only becomes 'sent' when n8n confirms the email went out. A row
-- stuck in 'approved' is visible, instead of a 'sent' that never happened.

-- --- outbox.status gains 'approved' -------------------------------------------------
-- Postgres named v2's inline check "outbox_status_check" (table_column_check).
-- Drop it and add the wider one under the same name.
alter table public.outbox drop constraint if exists outbox_status_check;
alter table public.outbox add constraint outbox_status_check
    check (status in ('pending_approval', 'approved', 'sent', 'rejected'));

-- An 'approved' row always records when a human approved it. (v2's rule that a
-- 'sent' row needs approved_at and sent_at stays as it is.)
alter table public.outbox drop constraint if exists outbox_approved_check;
alter table public.outbox add constraint outbox_approved_check
    check (status <> 'approved' or approved_at is not null);

-- --- outbox.sent_to: where the email really went ------------------------------------
-- Set when n8n confirms a real send. During testing that's your own inbox
-- (TEST_RECIPIENT), not to_email, so the record never claims a lead got an
-- email they didn't. Empty on a 'sent' row = a simulated send (nothing emailed).
alter table public.outbox add column if not exists sent_to text;
