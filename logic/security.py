"""Security that applies across the app: who is still logged in, how often things may be tried, and what
browsers are told to allow. Wire it up with `security.init_app(app)`.

- Rate limits are shared by all gunicorn workers through a small SQLite file in /tmp (like the vendor files
  in llm_vendors.py). They start from zero when the container is replaced. One machine only: see the notes
  in gunicorn.conf.py before running Tasker on a second one.
- Every login carries a stamp made from the user's password hash. Changing the password or deleting the
  account changes the stamp, which ends every login made before.
"""
import hashlib
import hmac
import ipaddress
import os
import re
import sqlite3
import threading
import time
import uuid

import psycopg2
from flask import request, session
from flask.sessions import SecureCookieSessionInterface

from logic import applog
from logic.tasks_db import get_db_connection

MINUTE, HOUR = 60, 3600


# --- rate limits ------------------------------------------------------------------------------------------

_LIMITS_FILE = "/tmp/nlp_tasker_limits.db"
_KEEP = 24 * HOUR           # no limit looks further back than this
_turn = threading.Lock()    # one thread per worker at the file: with many at once SQLite lets some wait for seconds


def _limits_db():
    db = sqlite3.connect(_LIMITS_FILE, timeout=2, isolation_level=None)
    db.execute("PRAGMA synchronous = OFF")      # losing a few counts in a crash is fine
    db.execute("CREATE TABLE IF NOT EXISTS hits (key TEXT, at REAL, ticket TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS hits_key ON hits (key, at)")
    return db


def take(*rules):
    """Count one try against every rule, (key, how many, in how many seconds). Returns a ticket for undo(),
    or None if any rule is already used up (then nothing is counted). Counting comes before the work, so
    many tries at the same moment can't slip through together."""
    ticket = uuid.uuid4().hex
    _turn.acquire()
    try:
        db = _limits_db()
        try:
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            for key, limit, seconds in rules:
                used, = db.execute("SELECT count(*) FROM hits WHERE key = ? AND at > ?", (key, now - seconds)).fetchone()
                if used >= limit:
                    db.execute("ROLLBACK")
                    return None
            db.executemany("INSERT INTO hits VALUES (?, ?, ?)", [(key, now, ticket) for key, _, _ in rules])
            db.execute("DELETE FROM hits WHERE at < ?", (now - _KEEP,))
            db.execute("COMMIT")
        finally:
            db.close()
    except sqlite3.Error as e:
        # a broken counter must not lock everyone out
        applog.event("limits", f"rate limits are off: {e}", "error")
    finally:
        _turn.release()
    return ticket


def undo(ticket, *keys):
    """The try was fine after all (a correct password): don't count it, and forget earlier ones for these keys."""
    try:
        db = _limits_db()
        try:
            db.execute("DELETE FROM hits WHERE ticket = ?", (ticket,))
            db.executemany("DELETE FROM hits WHERE key = ?", [(k,) for k in keys])
        finally:
            db.close()
    except sqlite3.Error as e:
        applog.event("limits", f"rate limits are off: {e}", "error")


def visitor_address():
    """The visitor's address for counting. An IPv6 user has a whole /64 to pick addresses from, so that counts as one."""
    ip = applog.client_ip()
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip[:60]
    return str(ipaddress.ip_network(f"{ip}/64", strict=False)) if address.version == 6 else ip


# --- logins that end when they should ---------------------------------------------------------------------

_STAMP_SECONDS = 15         # how long a worker trusts what it looked up; most page loads cost no extra query
_stamps = {}                # username -> (stamp or None, when it was looked up)
_stamps_lock = threading.Lock()


def login_stamp(username, secret, fresh=False):
    """The stamp a valid login of this user carries now, or None if there is no such user."""
    now = time.monotonic()
    if not fresh:
        found = _stamps.get(username)
        if found and now - found[1] < _STAMP_SECONDS:
            return found[0]
    with get_db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT pwhash FROM users WHERE username = %s", (username,))
        row = cur.fetchone()
    stamp = hmac.new(str(secret).encode(), str(row[0]).encode(), hashlib.sha256).hexdigest()[:32] if row else None
    with _stamps_lock:
        if len(_stamps) > 5000:
            _stamps.clear()
        _stamps[username] = (stamp, now)
    return stamp


# --- cookie and headers -----------------------------------------------------------------------------------

class _Sessions(SecureCookieSessionInterface):
    def get_cookie_secure(self, app):
        """Only ever send the login cookie over https, when the visitor came over https. Cloudflare says so
        in Cf-Visitor; plain http on the home network and in development keeps working."""
        return '"https"' in request.headers.get("Cf-Visitor", "") or request.is_secure


# What a page may load and talk to. The pages use inline scripts and onclick, so those stay allowed; scripts
# from anywhere else, sending data elsewhere, and showing Tasker inside another site are not. Exceptions:
# - Cloudflare adds its visitor statistics to every page.
# - Until December 2026 the landing page loaded three.js from jsdelivr. Cloudflare lets browsers keep a script
#   for a week, so phones may still run one that does. This line can go from February 2027.
_CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self' 'unsafe-inline' https://static.cloudflareinsights.com https://cdn.jsdelivr.net/npm/three@0.160.0/",
    "connect-src 'self' https://cloudflareinsights.com",
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com",
    "font-src 'self' https://fonts.gstatic.com",
    "img-src 'self' data: blob:",
    "worker-src 'self' blob:",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'self'",
))
_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}


# --- checks on what people send ---------------------------------------------------------------------------

_USERNAME = re.compile(r"[\w.\- ]{3,30}")
MIN_PASSWORD, MAX_PASSWORD = 8, 200


def valid_username(name):
    """Letters, digits, spaces and . _ - only: names end up in emails and logs."""
    return bool(_USERNAME.fullmatch(name))


def valid_push_endpoint(url):
    """A push service's address is always https with a public name. The notification runner checks where
    the name leads before it sends anything there."""
    m = re.fullmatch(r"https://([a-z0-9.-]+\.[a-z]{2,})(:443)?/\S*", url, re.IGNORECASE) if isinstance(url, str) else None
    return bool(m) and len(url) <= 1000 and not m.group(1).lower().endswith((".local", ".internal", ".lan", ".home"))


def site_url():
    """Where links in emails point. From TASKER_LOGIN_URL, never from the request: a visitor picks the
    address in their own request, and could have the link in someone else's email lead to their site."""
    login = os.environ.get("TASKER_LOGIN_URL") or ""
    m = re.match(r"https?://[^/]+", login)
    return m.group(0) if m else request.host_url.rstrip("/")      # not set: development


def init_app(app):
    app.session_interface = _Sessions()
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"       # other sites can't make a logged-in browser change things
    app.config["SESSION_REFRESH_EACH_REQUEST"] = False  # see _end_old_logins
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024        # the biggest real request is a couple of KB

    @app.before_request
    def _end_old_logins():
        if request.endpoint == "static" or "username" not in session:
            return
        try:
            stamp = login_stamp(session["username"], app.secret_key)
        except psycopg2.Error as e:
            applog.event("db", f"could not check a login: {e}", "error")
            return          # no database means no tasks to show either; don't log everyone out over it
        if stamp is None or not hmac.compare_digest(str(session.get("stamp")), stamp):
            session.pop("username", None)      # the chosen theme stays
            session.pop("stamp", None)
        elif session.get("day") != (today := int(time.time() // (24 * HOUR))):
            # a login lasts a week from the last visit. Renewing the cookie once a day is enough for that;
            # signing a new one for every request took a sixth of Tasker's own time
            session["day"] = today

    @app.before_request
    def _no_null_bytes():
        # no form has a reason to send one, and Postgres can't store it
        if request.method == "POST" and any("\x00" in value for value in request.form.values()):
            return "Bad Request", 400

    @app.after_request
    def _protect(response):
        for name, value in _HEADERS.items():
            response.headers.setdefault(name, value)
        if response.mimetype == "text/html":
            response.headers.setdefault("Content-Security-Policy", _CSP)
        return response
