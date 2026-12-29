# Gunicorn reads ./gunicorn.conf.py from the working directory on its own, so
# this applies even when the compose file overrides the command. Flags on the
# command line (-b, -w, --threads) still win over anything set here.
#
# RUNNING TASKER ON MORE THAN ONE MACHINE
# Everything below assumes one machine with several workers. Before adding a second one:
#   - Rate limits (logic/security.py) are counted in a SQLite file in /tmp, so each machine would count on its
#     own. Move the counts to a Postgres table (UNLOGGED is enough) that they all share. Don't put the SQLite
#     file on a network drive: its locking isn't reliable there.
#   - FLASK_SECRET_KEY has to be the same everywhere, or people get logged out whenever they switch machines.
#   - The clocks have to agree (NTP). A login cookie carries the time it was made, and one from even a fraction
#     of a second in the future is refused.
#   - Database connections add up: workers x DB_CONNECTIONS (logic/tasks_db.py) per machine, plus the Canvas sync
#     and the notification runner. Keep the total under Postgres's max_connections.
#   - Each machine picks its own LLM vendor (state in /tmp, logic/llm_vendors.py), which is fine. But they share the
#     vendors' limits: set TASKER_MACHINES to how many there are, on all of them. Every worker also pings both
#     vendors every 2 minutes: 4 more workers are about 2,900 more calls a day to each (VENDOR_LIMITS subtracts them).
#   - The notification runner must keep running in one place only, or reminders go out twice. The Canvas sync
#     guards itself: a second copy just stands by.
#   - The database stays on one machine, so a second copy of the app adds capacity, not a backup.
import os
import sys

sys.path.insert(0, os.getcwd())

from gunicorn.glogging import Logger

from logic import applog


class TaskerLogger(Logger):
    """Gunicorn's own lines (boot, worker exit, errors) in the app's log format."""

    def setup(self, cfg):
        super().setup(cfg)
        for handler in self.error_log.handlers:
            handler.setFormatter(applog.LineFormatter(actor="gunicorn", area="server"))


logger_class = TaskerLogger
