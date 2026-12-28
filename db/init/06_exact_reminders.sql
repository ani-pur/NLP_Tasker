-- "Remind me in 30 min" is a moment, not a time before the task: it must stay where it is when the task
-- is moved to another day. exact marks those reminders.
--
-- Run it against the prod/testing database BEFORE deploying the code that uses it:
--   psql -U <user> -d tasker -f db/init/06_exact_reminders.sql
-- Safe to run more than once, and the code from before it keeps working with it.

BEGIN;

ALTER TABLE public.notifications ADD COLUMN IF NOT EXISTS exact boolean NOT NULL DEFAULT false;

COMMIT;
