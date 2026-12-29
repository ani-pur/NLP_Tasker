import psycopg2
from psycopg2.pool import ThreadedConnectionPool
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
import json
import os
import re
import select
import threading
from logic import applog

# Database connections per worker. Far fewer than threads is fine: a request holds one for about a millisecond,
# and none at all while it waits for the LLM. When all are taken, the next request waits its turn. Together the
# workers of every app on this database have to stay under Postgres's max_connections.
DB_CONNECTIONS = 4          # per worker. Load tested: 2 to 20 are equally fast, 4 has the fewest slow answers
_free_connections = threading.BoundedSemaphore(DB_CONNECTIONS)

db_pool = ThreadedConnectionPool(
    minconn=1,
    maxconn=DB_CONNECTIONS,
    dbname=os.environ.get('POSTGRES_DB'),
    user=os.environ.get('POSTGRES_USER'),
    password=os.environ.get('POSTGRES_PASSWORD'),
    host=os.environ.get('POSTGRES_HOST'),
    port=os.environ.get('POSTGRES_PORT'),
    keepalives=1,
    keepalives_idle=60,
    keepalives_interval=10,
    keepalives_count=5,
)

# psycopg2's pool closes every connection it gets back beyond `minconn`, and opening a new one takes longer than
# most queries, so it is told to keep them all. Set here and not in the call above, which would open them all at
# startup: this way they are only opened when requests really overlap.
db_pool.minconn = DB_CONNECTIONS


def _hung_up(conn):
    """True if the server closed this idle connection (e.g. Postgres restarted). Free for a healthy one:
    nothing should be waiting to be read on an idle connection, except the server's goodbye."""
    waiting = select.poll()
    waiting.register(conn, select.POLLIN)
    if not waiting.poll(0):
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
        conn.rollback()
        return False
    except psycopg2.Error:
        return True


# checkout pool connection
@contextmanager
def get_db_connection():
    with _free_connections:
        conn = db_pool.getconn()
        while _hung_up(conn):       # ends at a live one or a new one; if the database is down, getconn() raises
            db_pool.putconn(conn, close=True)
            conn = db_pool.getconn()
        try:
            yield conn
        finally:
            # a connection that broke (DB restart, network drop) is thrown away instead of going back
            # into the pool, where every later checkout would fail on it
            db_pool.putconn(conn, close=bool(conn.closed))


def utc_now():
    """Naive UTC, the convention task_datetime and notify_at values are written in."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


# the early reminder the trg_set_early_notify_at trigger (db/init/01_schema.sql) sets before every task
EARLY_REMINDER = timedelta(hours=3)


def insert_task(cur, username, task_name, task_time, task_description, due_date, color,
                reminder_display, task_datetime, own_reminder=None, exact=False):
    """INSERT one task plus its reminders inside the caller's transaction; returns the new task id.
    Shared by add_task (typed tasks) and the Canvas sync (logic/ics_sync.py).
    task_time is a datetime.time or None.

    Every task with a date is reminded about at its due time, plus the early one from the trigger (the
    notification runner leaves that out when it was already past as the task was added). own_reminder is the
    one the user asked for, on top of those. exact: it's a set moment ("in 30 min") that doesn't move along
    when the task does."""
    cur.execute(
        "INSERT INTO tasks (username, "
        "task_name, "
        "task_time, "
        "task_description, "
        "due_date, "
        "color, "
        "reminder_display, "
        "task_datetime) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING tasks.id",
        (username, task_name, task_time, task_description, due_date, color, reminder_display, task_datetime)
    )
    task_id = cur.fetchone()[0]
    if task_datetime is not None:
        cur.execute(
            "INSERT INTO notifications (username, task_id, notify_at) "
            "VALUES (%s, %s, %s)",
            (username, task_id, task_datetime)
        )
    # not a second one for the same moment, and none for a moment that's already gone
    if (own_reminder is not None and own_reminder > utc_now()
            and (task_datetime is None or own_reminder not in (task_datetime, task_datetime - EARLY_REMINDER))):
        # early_sent: the trigger gives every row an early reminder, and the task already has one
        cur.execute(
            "INSERT INTO notifications (username, task_id, notify_at, early_sent, exact) "
            "VALUES (%s, %s, %s, TRUE, %s)",
            (username, task_id, own_reminder, exact)
        )
    return task_id


def ensure_reminder(cur, username, task_id, task_datetime):
    """Give a task that has no reminder the one every new task gets: at the due time, plus the early one
    from the trigger. Only what is still ahead, or it would fire the moment it's saved."""
    now = utc_now()
    if task_datetime > now:
        cur.execute(
            "INSERT INTO notifications (username, task_id, notify_at, early_sent) "
            "SELECT %(username)s, %(task_id)s, %(at)s, %(early_past)s "
            "WHERE NOT EXISTS (SELECT 1 FROM notifications WHERE task_id = %(task_id)s AND NOT exact)",
            {"username": username, "task_id": task_id, "at": task_datetime,
             "early_past": task_datetime - EARLY_REMINDER <= now}
        )


def shift_reminders(cur, username, task_id, delta, new_task_datetime):
    """A task's due time moved by delta: move its reminders with it, keeping their lead time. Call it
    AFTER updating tasks.task_datetime (the early-reminder trigger reads it). A reminder that ends up
    still ahead is re-armed; one that lands in the past is not, or it would fire the moment it's saved.
    Comparing against a naive UTC "now" matches how notify_at values are written.
    The early reminder belongs to the task's first row (see insert_task), so only that one is re-armed."""
    early_ahead = new_task_datetime is not None and new_task_datetime - EARLY_REMINDER > utc_now()
    cur.execute(
        "UPDATE notifications SET "
        "notify_at = notify_at + %(delta)s, "
        "sent = CASE WHEN notify_at + %(delta)s > %(now)s THEN FALSE ELSE sent END, "
        "early_sent = CASE WHEN %(early_ahead)s AND id = (SELECT min(id) FROM notifications "
        "WHERE task_id = %(task_id)s AND NOT exact) THEN FALSE ELSE early_sent END "
        "WHERE username = %(username)s AND task_id = %(task_id)s AND NOT exact",
        {"delta": delta, "now": utc_now(), "early_ahead": early_ahead, "username": username, "task_id": task_id}
    )

# json to dict
def parse_api_response(jsonInput: str) -> dict:
    if not jsonInput or not jsonInput.strip():
        raise ValueError("Empty API response")

    # Extract the first JSON object from the response (helps when changing models, some models respond with sum bullshit before/after the expected json, others are smarter and return just a simple json)
    match = re.search(r"\{.*\}", jsonInput, re.DOTALL)
    if not match:
        raise ValueError(f"No JSON object found in API response: {jsonInput!r}")

    cleaned = match.group(0)

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON after sanitization: {cleaned!r}") from e


_TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(?:([ap])\.?m\.?)?", re.IGNORECASE)


def parse_time(text) -> time | None:
    """"5:00 PM" -> datetime.time, None when there's no time. Also reads the other ways a model may write
    it ("5:00PM", "5 PM", "5:00 p.m.", "17:00"). Raises ValueError for anything else. The task and its
    reminders are both built from this one result, so they can't disagree."""
    if text is None:
        return None
    if not isinstance(text, str):
        raise ValueError(f"not a time: {text!r}")
    text = text.strip()
    if text.lower() in ("", "null", "none"):
        return None
    m = _TIME.fullmatch(text)
    if not m or not (m.group(2) or m.group(3)):     # a bare "5" could be either half of the day
        raise ValueError(f"not a time: {text!r}")
    hour, minute, half = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if half:
        if not 1 <= hour <= 12:
            raise ValueError(f"not a time: {text!r}")
        hour = hour % 12 + (12 if half == "p" else 0)
    return time(hour, minute)


def parse_date(text) -> date | None:
    """"14 Mar 2026" -> datetime.date, None when there's no date. Raises ValueError for anything else."""
    if not text:
        return None
    if not isinstance(text, str):
        raise ValueError(f"not a date: {text!r}")
    return datetime.strptime(text.strip(), "%d %b %Y").date()


# a task with a date but no time is due at the end of that day
NO_TIME = time(23, 59)


def _build_task_datetime(due_date, task_time, utc_offset_minutes, tz_name=None):
    """Combine due_date + task_time into a single UTC datetime.

    due_date, task_time: datetime.date and datetime.time, either can be None
    utc_offset_minutes: from JS Date.getTimezoneOffset() (e.g. 300 for EST=UTC-5)
    tz_name: the browser's IANA timezone, e.g. "America/Chicago", or None
    """
    if due_date is None:
        return None
    local_dt = datetime.combine(due_date, NO_TIME if task_time is None else task_time)

    # convert to UTC. Preferred: the timezone name, which gives the offset that applies ON THE DUE DATE.
    # utc_offset_minutes is the browser's offset right now, so across a clock change (DST) it is an
    # hour off and the reminders with it.
    if isinstance(tz_name, str) and tz_name:
        try:
            return local_dt.replace(tzinfo=ZoneInfo(tz_name)).astimezone(timezone.utc).replace(tzinfo=None)
        except Exception:
            pass    # unknown or malformed name (it comes from the browser): fall back to the offset below

    # fallback: JS getTimezoneOffset() returns minutes to ADD to get UTC
    # e.g. EST (UTC-5) returns 300, IST (UTC+5:30) returns -330
    if utc_offset_minutes is not None:
        local_dt = local_dt + timedelta(minutes=utc_offset_minutes)

    return local_dt



def parse_moment(value):
    """The moment of an "in 30 min" reminder as the page sends it ("2026-12-28T15:30:00.000Z"), as naive
    UTC. None if it isn't one, or is further off than the page allows (24 hours)."""
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            return None
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError, OverflowError):
        return None
    return moment if moment < utc_now() + timedelta(hours=25) else None


def read_reply(reply: str) -> dict:
    """The LLM's reply with its time and date as Python has them. Raises ValueError when no task can be made of it."""
    fields = parse_api_response(reply)
    name = fields.get('task_name')
    if not isinstance(name, str) or not name.strip():
        raise ValueError("no task name in API response")
    fields.update(task_time=parse_time(fields.get('task_time')), due_date=parse_date(fields.get('due_date')))
    return fields


# add task to db
def add_task(username: str, jsonInput: str, task_data: dict, color: str = '#FFFFFF',
             notif_time_offset=0, notif_absolute_time=None, reminder_display=None, notif_at=None):
    """Save the task in an LLM reply, with its reminders. Returns the new task id, or None if the database
    said no. Raises ValueError when the reply can't be used."""
    sendToDb = read_reply(jsonInput)
    task_name, task_time = sendToDb['task_name'], sendToDb['task_time']
    task_description, due_date = sendToDb.get('task_description'), sendToDb['due_date']

    userInput = task_data.get('task_description')
    user_tz_metadata = task_data.get('user_tz_metadata', {})
    utc_offset_minutes = user_tz_metadata.get('utc_offset_minutes') if isinstance(user_tz_metadata, dict) else None
    tz_name = user_tz_metadata.get('user timezone: ') if isinstance(user_tz_metadata, dict) else None

    # build normalized UTC datetime for notifications
    task_datetime_utc = _build_task_datetime(due_date, task_time, utc_offset_minutes, tz_name)

    # the reminder the user asked for, if any. The one at the due time comes on its own (insert_task)
    own_reminder = parse_moment(notif_at)
    exact = own_reminder is not None        # "in 30 min": that moment, whatever day the task is due
    if not exact and notif_absolute_time and due_date:
        # "remind at 2:00 PM" → that time on the due date
        reminder_time = parse_time(notif_absolute_time)
        if reminder_time is not None:
            own_reminder = _build_task_datetime(due_date, reminder_time, utc_offset_minutes, tz_name)
    elif not exact and task_datetime_utc is not None:
        # "30 min before" → offset hours before task time
        try:
            own_reminder = task_datetime_utc - timedelta(hours=float(notif_time_offset or 0))
        except (ValueError, TypeError, OverflowError):
            pass

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                # cut to the column sizes: a long value is no reason to lose the task
                task_id = insert_task(cur, username, task_name[:150], task_time,
                                      str(task_description)[:500] if task_description else None, due_date, color,
                                      str(reminder_display)[:10] if reminder_display else None,
                                      task_datetime_utc, own_reminder, exact)

                cur.execute(
                    "INSERT INTO sftdata (username, user_input, api_response, user_tz_metadata) VALUES (%s, %s, %s, %s)",
                    (username, userInput, jsonInput[:10000], str(user_tz_metadata)[:10000])
                )
                conn.commit()
                return task_id
            except psycopg2.Error as e:
                applog.event('db', f"add_task failed for {username}: {e}", 'error')
                conn.rollback()
                return None


# fetch tasks from db
def get_all_tasks(username):
    """The user's tasks as rows for GET /tasks, or None if the database failed."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                # a single read needs no BEGIN and ROLLBACK around it: one trip to the database instead of three
                conn.autocommit = True
                cur.execute(
                    "SELECT "
                    "tasks.id, "
                    "tasks.username, "
                    "tasks.task_name, "
                    "to_char(tasks.task_time, 'HH12:MI AM') AS task_time, "
                    "tasks.task_description, "
                    # the format the templates parse ("Sat, 14 Mar 2026 00:00:00 GMT"), which is what Flask
                    # turns a date into. Writing it here saves Flask from doing it row by row in Python.
                    "to_char(tasks.due_date, 'Dy, DD Mon YYYY') || ' 00:00:00 GMT' AS due_date, "
                    "tasks.color, "
                    "tasks.reminder_display, "
                    # templates read rows by position, so new columns only ever go on the end
                    "(ics_imports.id IS NOT NULL) AS is_imported, "     # [8] from a Canvas feed: dates are locked
                    "ics_imports.canvas_url "                            # [9] the assignment's page in Canvas
                    "FROM tasks "
                    "LEFT JOIN ics_imports ON ics_imports.task_id = tasks.id "
                    "WHERE tasks.username = %s "
                    "ORDER BY tasks.due_date ASC, tasks.task_time ASC NULLS LAST;",
                    (username,)
                )
                rows = cur.fetchall()
                return rows

            except psycopg2.Error as e:
                applog.event('db', f"get_all_tasks failed for {username}: {e}", 'error')
                return None
            finally:
                if not conn.closed:
                    conn.autocommit = False     # the next one to get this connection may be writing



# edit an existing task's fields directly (no LLM re-extraction).
# Accepts the same field shape the frontend already builds for add, minus the
# NL parsing: caller passes already-resolved name/desc/time/date/color.
# Recomputes task_datetime (UTC) and shifts any linked notification's notify_at
# by the same delta so the reminder keeps its original lead time ("in 30 min" ones stay put).
# Raises ValueError for a date or time it can't read.
def edit_task(username, task_id, task_name, task_time, task_description,
              due_date, color, utc_offset_minutes=None, tz_name=None):
    task_time = parse_time(task_time)
    due_date = parse_date(due_date)
    new_task_datetime = _build_task_datetime(due_date, task_time, utc_offset_minutes, tz_name)

    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                # grab the old datetime first so we can shift the notification by the delta. FOR UPDATE:
                # two saves at once must not both measure from the same old time and shift it twice.
                cur.execute(
                    "SELECT task_datetime, EXISTS (SELECT 1 FROM ics_imports WHERE ics_imports.task_id = tasks.id) "
                    "FROM tasks WHERE username = %s AND id = %s FOR UPDATE",
                    (username, task_id)
                )
                row = cur.fetchone()
                if row is None:
                    return False
                old_task_datetime, imported = row

                if imported:
                    # Canvas owns an imported task's due date: whatever date/time the client sent is
                    # ignored, so its reminders stay where they are. Name, description, color are editable.
                    cur.execute(
                        "UPDATE tasks SET task_name = %s, task_description = %s, color = %s "
                        "WHERE username = %s AND id = %s",
                        (task_name, task_description, color, username, task_id)
                    )
                    conn.commit()
                    return True

                cur.execute(
                    "UPDATE tasks SET "
                    "task_name = %s, "
                    "task_time = %s, "
                    "task_description = %s, "
                    "due_date = %s, "
                    "color = %s, "
                    "task_datetime = %s "
                    "WHERE username = %s AND id = %s",
                    (task_name, task_time, task_description, due_date, color,
                     new_task_datetime, username, task_id)
                )

                if new_task_datetime is None:
                    # the date was removed: nothing left to remind about
                    cur.execute("DELETE FROM notifications WHERE username = %s AND task_id = %s", (username, task_id))
                    cur.execute("UPDATE tasks SET reminder_display = NULL WHERE username = %s AND id = %s",
                                (username, task_id))
                else:
                    if old_task_datetime is not None:
                        # keep the reminder's lead time: shift notify_at by however much the task moved
                        shift_reminders(cur, username, task_id, new_task_datetime - old_task_datetime,
                                        new_task_datetime)
                    ensure_reminder(cur, username, task_id, new_task_datetime)

                conn.commit()
                return True
            except psycopg2.Error as e:
                applog.event('db', f"edit_task failed for {username} task {task_id}: {e}", 'error')
                conn.rollback()
                return False


# delete_task(username, task_id)
def delete_task(username, task_id):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "DELETE FROM tasks WHERE tasks.username = %s AND tasks.id = %s ",(username,task_id)
                )
                conn.commit()
                return True
            except psycopg2.Error as e:
                applog.event('db', f"delete_task failed for {username} task {task_id}: {e}", 'error')
                conn.rollback()



# --- Canvas calendar feed (the sync itself runs in logic/ics_sync.py) ---

# the sync worker stamps ics_sync_heartbeat every ~30s; a slow LLM lookup can stretch one loop to a few minutes
SYNC_STALE_AFTER = '5 minutes'

# the feed the Canvas panel is about: the live one, else one Canvas stopped serving (so the panel can say so)
_CURRENT_FEED = ("FROM ics_feeds f WHERE f.username = %s AND (f.disabled_at IS NULL OR f.disabled_reason = 'dead') "
                 "ORDER BY (f.disabled_at IS NULL) DESC, f.id DESC LIMIT 1")


def finished_courses(dates: dict, now) -> set:
    """The classes from an earlier semester, given {course: (first due, last due)}: nothing due for three
    weeks, and another class started after their last work. So they stay listed over the break and go once
    new ones show up, while a class that is just quiet for a while stays."""
    return {key for key, (_, last) in dates.items()
            if last and last < now - timedelta(days=21)
            and any(first and first > last for first, _ in dates.values())}


def get_ics_feed(username: str):
    """What the settings panel shows. Never includes the URL (it's a login token)."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT EXISTS (SELECT 1 FROM ics_sync_heartbeat WHERE beat_at > now() - %s::interval)",
                            (SYNC_STALE_AFTER,))
                sync_running = cur.fetchone()[0]
                cur.execute(
                    "SELECT f.id, f.host, f.last_success_at, f.last_error, f.disabled_reason, f.next_sync_at, f.sync_stage, "
                    "(SELECT count(*) FROM ics_imports i JOIN tasks t ON t.id = i.task_id WHERE i.feed_id = f.id) "
                    + _CURRENT_FEED,
                    (username,)
                )
                row = cur.fetchone()
                courses, deleted = [], []
                if row:
                    # each course with its color, named like its tasks are (the course name, else its code)
                    cur.execute(
                        "SELECT c.course_key, c.color, n.short_name, c.first_due_at, c.last_due_at FROM ics_course_colors c "
                        "LEFT JOIN course_names n ON n.host = %s AND n.course_key = c.course_key "
                        "WHERE c.feed_id = %s ORDER BY coalesce(n.short_name, c.course_key)",
                        (row[1], row[0])
                    )
                    rows = cur.fetchall()
                    finished = finished_courses({key: (first, last) for key, _, _, first, last in rows}, utc_now())
                    courses = [{"key": key, "color": color, "name": short or key.split('/')[0],
                                "code": key.replace('/', ' / ')} for key, color, short, _, _ in rows if key not in finished]
                    # upcoming Canvas assignments the user deleted, with Canvas's latest title + due date
                    cur.execute(
                        "SELECT i.id, i.canvas_title, coalesce(n.short_name, split_part(i.course_key, '/', 1)), i.canvas_due_at, c.color "
                        "FROM ics_imports i LEFT JOIN course_names n ON n.host = %s AND n.course_key = i.course_key "
                        "LEFT JOIN ics_course_colors c ON c.feed_id = i.feed_id AND c.course_key = i.course_key "
                        "WHERE i.feed_id = %s AND i.task_id IS NULL AND i.canvas_due_at > %s ORDER BY i.canvas_due_at",
                        (row[1], row[0], utc_now())
                    )
                    deleted = [{"id": i, "title": title, "course": course, "due": due.isoformat() + "Z", "color": color}
                               for i, title, course, due, color in cur.fetchall()]
                conn.commit()
            except psycopg2.Error as e:
                applog.event('db', f"get_ics_feed failed for {username}: {e}", 'error')
                conn.rollback()
                return None
    if row is None:
        return {"state": "none", "sync_running": sync_running}
    _, host, last_success_at, last_error, disabled_reason, next_sync_at, sync_stage, task_count = row
    if disabled_reason == 'dead':
        # Canvas refused it: a link that never worked was mistyped/old, one that did was reset
        state = "rejected" if last_success_at is None else "dead"
    elif last_error:
        state = "retrying"      # last attempt failed; the worker tries again on its own
    elif last_success_at is None:
        state = "pending"       # saved, first sync hasn't happened yet
    else:
        state = "ok"
    return {
        "state": state,
        "host": host,
        "last_synced": last_success_at.isoformat() if last_success_at else None,
        "next_sync": next_sync_at.isoformat() if next_sync_at and disabled_reason is None else None,
        # first import in progress: which step, and since when (saving sets next_sync_at to the save time)
        "stage": sync_stage if state == "pending" else None,
        "queued_at": next_sync_at.isoformat() if state == "pending" and next_sync_at else None,
        "task_count": task_count,
        "sync_running": sync_running,
        "courses": courses,
        "deleted": deleted,
    }


def set_course_color(username: str, course_key: str, color: str):
    """Give one of the user's Canvas courses a new color. Its tasks follow, except ones the user
    recolored by hand (their color no longer matches the course's old one); so do future imports.
    Returns how many tasks changed, or None if there's no such course."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "SELECT c.feed_id, c.color FROM ics_course_colors c "
                    "WHERE c.course_key = %s AND c.feed_id = (SELECT f.id " + _CURRENT_FEED + ") FOR UPDATE",
                    (course_key, username)
                )
                row = cur.fetchone()
                if row is None:
                    conn.rollback()
                    return None
                feed_id, old = row
                cur.execute(
                    "UPDATE tasks t SET color = %s FROM ics_imports i "
                    "WHERE i.task_id = t.id AND i.feed_id = %s AND i.course_key = %s AND lower(t.color) = lower(%s)",
                    (color, feed_id, course_key, old)
                )
                changed = cur.rowcount
                cur.execute("UPDATE ics_course_colors SET color = %s WHERE feed_id = %s AND course_key = %s",
                            (color, feed_id, course_key))
                conn.commit()
                return changed
            except psycopg2.Error as e:
                applog.event('db', f"set_course_color failed for {username}: {e}", 'error')
                conn.rollback()
                return None


SAVE_COOLDOWN = '10 seconds'     # between link saves by one user: each save triggers a full-term fetch


def save_ics_feed(username: str, url: str, host: str, tz: str) -> str:
    """Save (or replace) the user's feed and wake the worker to sync it now. Returns:
      "saved"      stored; the worker is on it
      "unchanged"  the same, working link again: nothing to redo
      "too_soon"   another save within SAVE_COOLDOWN (each one costs a full-term fetch from Canvas)
      "taken"      another Tasker account already has this link (a link is one person's Canvas login)
      "error"      the database said no
    A feed from a host this user had before is brought back rather than created again, so its imports
    carry on and nothing gets imported twice. Switching to a different host retires the old feed; its
    tasks stay."""
    reset = ("url = %s, tz = %s, disabled_at = NULL, disabled_reason = NULL, last_hash = NULL, last_success_at = NULL, "
             "last_error = NULL, fail_count = 0, sync_stage = NULL, next_sync_at = now(), saved_at = now()")
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                # the live feed row also serializes this user's saves
                cur.execute("SELECT id, host, url, last_error FROM ics_feeds "
                            "WHERE username = %s AND disabled_at IS NULL FOR UPDATE", (username,))
                live = cur.fetchone()
                if live and live[1] == host and live[2] == url and live[3] is None:
                    conn.rollback()
                    return "unchanged"
                cur.execute("SELECT EXISTS (SELECT 1 FROM ics_feeds WHERE username = %s AND saved_at > now() - %s::interval)",
                            (username, SAVE_COOLDOWN))
                if cur.fetchone()[0]:
                    conn.rollback()
                    return "too_soon"
                cur.execute("SELECT EXISTS (SELECT 1 FROM ics_feeds WHERE url = %s AND username <> %s AND disabled_at IS NULL)",
                            (url, username))
                if cur.fetchone()[0]:
                    conn.rollback()
                    return "taken"
                if live and live[1] == host:
                    cur.execute(f"UPDATE ics_feeds SET {reset} WHERE id = %s", (url, tz, live[0]))
                else:
                    if live:
                        cur.execute("UPDATE ics_feeds SET disabled_at = now(), disabled_reason = 'user', url = '' "
                                    "WHERE id = %s", (live[0],))
                    cur.execute("SELECT id FROM ics_feeds WHERE username = %s AND host = %s "
                                "ORDER BY id DESC LIMIT 1 FOR UPDATE", (username, host))
                    old = cur.fetchone()
                    if old:
                        cur.execute(f"UPDATE ics_feeds SET {reset} WHERE id = %s", (url, tz, old[0]))
                    else:
                        cur.execute("INSERT INTO ics_feeds (username, url, host, tz, saved_at) VALUES (%s, %s, %s, %s, now())",
                                    (username, url, host, tz))
                # wake the sync worker now instead of at its next 30s check (delivered on commit)
                cur.execute("NOTIFY ics_sync")
                conn.commit()
                return "saved"
            except psycopg2.IntegrityError as e:
                # lost a race: the same link saved by someone else (ics_feeds_one_live_url), or this
                # user's own double-click (ics_feeds_one_live_per_user)
                conn.rollback()
                return "taken" if "one_live_url" in str(e) else "too_soon"
            except psycopg2.Error as e:
                applog.event('db', f"save_ics_feed failed for {username}: {e}", 'error')
                conn.rollback()
                return "error"


def remove_ics_feed(username: str) -> bool:
    """Stop syncing. The imported tasks stay; the stored link is wiped."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "UPDATE ics_feeds SET disabled_at = COALESCE(disabled_at, now()), disabled_reason = 'user', url = '' "
                    "WHERE username = %s AND (disabled_at IS NULL OR disabled_reason = 'dead')",
                    (username,)
                )
                conn.commit()
                return True
            except psycopg2.Error as e:
                applog.event('db', f"remove_ics_feed failed for {username}: {e}", 'error')
                conn.rollback()
                return False


# --- Push Subscription CRUD ---

def save_push_subscription(username: str, endpoint: str, p256dh: str, auth: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "INSERT INTO push_subscriptions (username, endpoint, p256dh, auth) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (username, endpoint) DO UPDATE SET p256dh = %s, auth = %s",
                    (username, endpoint, p256dh, auth, p256dh, auth)
                )
                conn.commit()
                return True
            except psycopg2.Error as e:
                applog.event('db', f"save_push_subscription failed for {username}: {e}", 'error')
                conn.rollback()
                return False


def delete_push_subscription(username: str, endpoint: str):
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "DELETE FROM push_subscriptions WHERE push_subscriptions.username = %s AND push_subscriptions.endpoint = %s",
                    (username, endpoint)
                )
                conn.commit()
                return True
            except psycopg2.Error as e:
                applog.event('db', f"delete_push_subscription failed for {username}: {e}", 'error')
                conn.rollback()
                return False


# add pending signup request
def add_pending_approval(username: str, password_hash: str, email: str | None = None):
    """False if the name is taken, by an account or by another signup still waiting, or the write failed."""
    with get_db_connection() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "INSERT INTO pendingapprovals (username, password_hash, email) "
                    "SELECT %s, %s, %s WHERE NOT EXISTS (SELECT 1 FROM users WHERE username = %s)",
                    (username, password_hash, email, username)
                )
                conn.commit()
                return cur.rowcount == 1

            except psycopg2.Error as e:
                applog.event('db', f"add_pending_approval failed for {username!r}: {e}", 'error')
                conn.rollback()
                return False
