-- When each Canvas course's work starts and ends, so last semester's classes can drop off the Canvas panel
-- once new ones start (logic/tasks_db.py finished_courses).
--
-- Safe to run more than once, and only ADDS columns: run it against the prod/testing database BEFORE
-- deploying the code that uses them (the code before it doesn't mind the extra columns) with
--   psql -U <user> -d tasker -f db/init/05_course_dates.sql

BEGIN;

-- UTC, kept up to date by the sync worker. NULL until the feed is next read in full.
ALTER TABLE public.ics_course_colors ADD COLUMN IF NOT EXISTS first_due_at timestamp;
ALTER TABLE public.ics_course_colors ADD COLUMN IF NOT EXISTS last_due_at  timestamp;

COMMIT;
