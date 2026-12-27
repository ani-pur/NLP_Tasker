-- Indexes for the lookups the app does all day: one user's tasks, and one task's reminders.
--
-- Safe to run more than once, and only ADDS indexes: run it against the prod/testing database with
--   psql -U <user> -d tasker -f db/init/04_indexes.sql
-- On a fresh dev database it runs on its own (docker-entrypoint-initdb.d, after 03_ics_import.sql).
--
-- IF NOT EXISTS only looks at the name. To see whether a table already has the same index under another
-- name, look at  \d tasks  and  \d notifications  first.

BEGIN;

-- GET /tasks reads one user's tasks; without this it reads the whole table
CREATE INDEX IF NOT EXISTS idx_tasks_username ON public.tasks (username);

-- editing a task moves its reminders, and deleting one deletes them (ON DELETE CASCADE): both look them up by task
CREATE INDEX IF NOT EXISTS idx_notifications_task_id ON public.notifications (task_id);

COMMIT;

ANALYZE public.tasks;
ANALYZE public.notifications;
