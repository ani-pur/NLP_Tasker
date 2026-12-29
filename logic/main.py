from flask import Flask, render_template, request, redirect, url_for, session, jsonify, send_from_directory, make_response
from logic import hasher
from logic import tasks_db as tasks
from logic import llm_vendors as api
from logic import applog
from logic import ics_feed
from logic import colors
from logic import ics_sync
from logic import security
from logic.security import HOUR, MINUTE
from zoneinfo import ZoneInfo
import hashlib
import os
from datetime import timedelta
from functools import lru_cache
import threading
import subprocess
import sys
import json
import urllib.request
from urllib.parse import quote


app = Flask(__name__)
app.secret_key = os.environ.get('FLASK_SECRET_KEY')
app.permanent_session_lifetime = timedelta(weeks=1)

VAPID_PUBLIC_KEY = os.environ.get('VAPID_PUBLIC_KEY', '')

# one clean line per request + one-line events (see applog.py)
applog.init_app(app)

# rate limits, ending old logins, cookie and page protections (see security.py)
security.init_app(app)


# "request your school" links in the Canvas panel (only UT Dallas is supported for now): a prefilled
# GitHub issue when TASKER_README_URL is the GitHub repo, and an email to TASKER_ADMIN_EMAIL. Either is
# left out when its setting is missing.
_REQUEST_TITLE = "Canvas support for <your school>"
_repo = (os.environ.get('TASKER_README_URL') or '').rstrip('/')
REQUEST_SCHOOL = {
    "issue": f"{_repo}/issues/new?title={quote(_REQUEST_TITLE)}" if _repo.startswith('https://github.com/') else None,
    "email": f"mailto:{os.environ['TASKER_ADMIN_EMAIL']}?subject={quote(_REQUEST_TITLE)}" if os.environ.get('TASKER_ADMIN_EMAIL') else None,
}


# the task color palette, defined once in colors.py; templates/_palette.html turns it into JS
@app.context_processor
def palette():
    return {"task_palette": colors.PALETTE, "no_color": colors.NO_COLOR, "request_school": REQUEST_SCHOOL}


# STATIC FILES: url_for('static', ...) adds ?v=<hash of the file>, and a request with that ?v may be kept for
# a year, so browsers and Cloudflare stop asking for files they already have. An edited file gets a new address.
@lru_cache
def _file_hash(path, mtime):
    with open(path, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()[:10]

@app.url_defaults
def _static_version(endpoint, values):
    if endpoint == 'static' and values.get('filename'):
        path = os.path.join(app.static_folder, values['filename'])
        try:
            values['v'] = _file_hash(path, os.path.getmtime(path))
        except OSError:
            pass        # no such file: leave the address alone, it's a 404 either way

app.get_send_file_max_age = lambda filename: 365 * 24 * 3600 if request.args.get('v') else None


# PAGES AND TASKS: a browser that already has the current version gets a 304 with no body instead of the
# whole thing again. The ETag comes from the content itself, so it can never be out of date.
@app.after_request
def _not_modified(response):
    if (request.method == 'GET' and response.status_code == 200 and not response.direct_passthrough
            and not response.cache_control and response.mimetype in ('text/html', 'application/json')
            and (response.content_length or 0) > 1024):        # not worth it for tiny replies
        response.cache_control.private = True
        response.cache_control.no_cache = True      # keep a copy, but always ask first
        response.add_etag(weak=True)
        response.make_conditional(request)
    return response


# Detects if the incoming request is from a mobile device by checking the user-agent header for mobile keywords
def is_mobile():
    user_agent = request.headers.get('User-Agent', '').lower()
    mobile_keywords = ['iphone', 'android', 'mobile']
    return any(keyword in user_agent for keyword in mobile_keywords)  #bless python
    

def discord_ping(username, email):
    def _send():
        url = os.environ.get("DISCORD_WEBHOOK_URL")
        if not url:
            return
            
        payload = json.dumps({"content": f"[!] Account request: [{username}] [{email}]"}).encode('utf-8')
        
        # Added User-Agent to bypass Discord's anti-bot 403 block
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "TaskerApp/1.0" 
        }
        
        req = urllib.request.Request(url, data=payload, headers=headers)
        
        try:
            urllib.request.urlopen(req, timeout=5)
        except Exception as e:
            applog.event('webhook', f"discord signup ping failed: {e}", 'warn')

    threading.Thread(target=_send, daemon=True).start()


# emailHandler.py is a standalone script: run it off-thread and log how it went
def send_email(what, *args):
    def _run():
        try:
            r = subprocess.run([sys.executable, "logic/emailHandler.py", *args],
                               capture_output=True, text=True, timeout=60)
        except Exception as e:
            applog.event('email', f"{what} did not run: {e}", 'error')
            return
        if r.returncode == 0:
            applog.event('email', f"{what} sent")
        else:
            last = (r.stderr or r.stdout).strip().splitlines()[-1:] or ['no output']
            applog.event('email', f"{what} FAILED (exit {r.returncode}): {last[0]}", 'error')

    threading.Thread(target=_run, daemon=True).start()


# PWA ENDPOINTS 
@app.get("/pwa/manifest.webmanifest")
def pwa_manifest():
    return send_from_directory("static","manifest.webmanifest")

@app.get("/pwa/icon-192.png")
def pwa_icon_192():
    return send_from_directory("static", "icon-192.png")

@app.get("/pwa/icon-512.png")
def pwa_icon_512():
    return send_from_directory("static", "icon-512.png")

# iOS ignores the manifest's icons: "Add to Home Screen" uses the page's apple-touch-icon link, or else
# asks for /apple-touch-icon(-precomposed).png at the site root. Both get the 192 icon.
@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    return send_from_directory("static", "icon-192.png")

# browser tab icon: Chrome/Firefox/Edge ask for /favicon.ico on every page by themselves. A tight crop of
# the 192 icon's "t" (16/32/48px in one file) so it stays readable at tab size.
@app.get("/favicon.ico")
def favicon():
    return send_from_directory("static", "favicon.ico", mimetype="image/vnd.microsoft.icon")

@app.get("/sw.js")
def service_worker():
    response = make_response(send_from_directory("static", "sw.js"))
    response.headers['Service-Worker-Allowed'] = '/'
    response.headers['Content-Type'] = 'application/javascript'
    return response

# HEALTH CHECK
@app.get('/health-check')
def health_check():
    return jsonify({"Status": "Up"})

# Phones get their own landing page (landing_mobile.html); everything else gets landing.html.
# Chromium browsers send Sec-CH-UA-Mobile on every request without being asked, and it follows
# "Request desktop site"; the user-agent check covers Safari and Firefox. ?view=mobile|desktop forces one.
def wants_mobile_landing():
    view = request.args.get('view')
    if view in ('mobile', 'desktop'):
        return view == 'mobile'
    return request.headers.get('Sec-CH-UA-Mobile') == '?1' or is_mobile()

@app.route('/info', methods=['GET'])
def info():
    # ?embed=1: just the live demo, shown in the (desktop) dashboard's help overlay, so always the desktop page
    embed = request.args.get('embed') == '1'
    mobile = not embed and wants_mobile_landing()
    applog.note(applog.visitor() + (" · mobile page" if mobile else ""))
    response = make_response(render_template('landing_mobile.html' if mobile else 'landing.html', embed=embed))
    # same URL, different page per device: keep any cache from handing one device the other's page
    response.headers['Vary'] = 'User-Agent, Sec-CH-UA-Mobile'
    return response

# LOGIN ROUTE
@app.route('/login', methods=['GET', 'POST'])
def login():
    error = None
    if request.method == 'POST':
        input_pass = request.form.get('password', '').strip()
        input_username = request.form.get('username', '').strip()
        # wrong passwords only: a correct one is taken off the count again. A campus or phone network can
        # share one address, so the limit per address is loose and the one per name and address is tight.
        name, address = input_username[:60].lower(), security.visitor_address()
        ticket = security.take((f"login {name} {address}", 10, 15 * MINUTE), (f"login from {address}", 60, 15 * MINUTE),
                               (f"login as {name}", 100, HOUR))
        if ticket is None:
            applog.note(f"login BLOCKED, too many tries: user={input_username[:40]!r}", ok=False)
            return render_template('dual_login.html', error="Too many attempts. Wait a few minutes and try again."), 429
        user = hasher.verify_login(input_username, input_pass)
        if user:
            security.undo(ticket, f"login {name} {address}")
            session.permanent = True
            session['username'] = user
            session['stamp'] = security.login_stamp(user, app.secret_key, fresh=True)
            applog.note(f"login OK user={user!r}", ok=True)
            return redirect(url_for('index'))

        else:
            error = "Invalid password. Please try again."
            applog.note(f"login FAILED user={input_username[:40]!r}", ok=False)

    return render_template('dual_login.html', error=error)


# needs lots of cleanup, will do later
@app.route('/signup', methods=['GET','POST'])
def signup():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '').strip()
        email = request.form.get('email', '').strip()

        if not username or not password:
            applog.note("signup rejected: missing username or password", ok=False)
            return jsonify({"ok": False, "error": "Username and password are required"}), 400

        if security.take((f"signup from {security.visitor_address()}", 10, HOUR), ("signup", 60, HOUR)) is None:
            applog.note("signup BLOCKED: too many from this address, or in total", ok=False)
            return jsonify({"ok": False, "error": "Too many signups right now. Try again in an hour."}), 429

        # 30 and 80 are the column sizes in the users table: anything longer could never be approved
        if len(username) < 3 or len(username) > 30:
            applog.note(f"signup rejected: username length {len(username)}", ok=False)
            return jsonify({"ok": False, "error": "Username must be between 3 and 30 characters"}), 400

        if not security.valid_username(username):
            applog.note("signup rejected: characters not allowed in the username", ok=False)
            return jsonify({"ok": False, "error": "Usernames can only have letters, numbers, spaces and . _ -"}), 400

        if not security.MIN_PASSWORD <= len(password) <= security.MAX_PASSWORD:
            applog.note("signup rejected: password too short or too long", ok=False)
            return jsonify({"ok": False, "error": f"Password must be at least {security.MIN_PASSWORD} characters"}), 400

        if email and ('@' not in email or len(email) > 80):
            applog.note(f"signup rejected: bad email for user={username!r}", ok=False)
            return jsonify({"ok": False, "error": "Invalid email address"}), 400

        hashedPass = hasher.hash_password(password)
        success = tasks.add_pending_approval(username, hashedPass, email)

        if not success:
            applog.note(f"signup NOT saved user={username!r} (taken, or db write failed)", ok=False)
            return jsonify({
                "ok": False,
                "error": "Username already exists or request failed"
            }), 409

        applog.note(f"signup request saved user={username!r} email={email!r}, awaiting approval", ok=True)
        discord_ping(username, email)        # trigger webhook
        # run notifier script, couldn't be asked to integrate as function; will do someday
        send_email(f"admin notice for signup {username!r}", "--notifyAdmin", username, email)

        return jsonify({"ok": True}), 200

    return render_template('signup.html')




# PASSWORD RESET ROUTES

# Step 1: User submits email, we look up user and fire off a reset email if they exist
# Always shows the same message regardless of whether the email was found (prevents enumeration)
@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    message = None
    if request.method == 'POST':
        email = request.form.get('email', '').strip()

        # counted per address typed in, whether or not it has an account, so this gives nothing away
        if security.take((f"reset for {email[:80].lower()}", 3, HOUR), (f"reset from {security.visitor_address()}", 10, HOUR),
                         ("reset", 100, HOUR)) is None:
            applog.note("reset BLOCKED: too many requests", ok=False)
            return render_template('forgot_password.html', message="Too many requests. Check your inbox, or try again in an hour."), 429
        user = hasher.get_user_by_email(email) if email else None
        if user:
            username, email = user      # the link goes to the address on file
            token = hasher.generate_reset_token(username)
            reset_url = security.site_url() + f"/reset-password?token={token}"

            # fire reset email via subprocess (same pattern as signup notification)
            send_email(f"password reset link for {username!r}", "--resetPassword", username, email, reset_url)
            applog.note(f"reset requested for user={username!r}, emailing link")
        else:
            applog.note(f"reset requested for unknown email {email[:60]!r}", ok=False)

        # generic message regardless of outcome
        message = "If an account with that email exists, a reset link has been sent."

    return render_template('forgot_password.html', message=message)


# Step 2: User clicks reset link from email, enters new password + confirmation
# Token is validated (one-time use, 15-min expiry) before allowing password update
@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    error = None

    if request.method == 'GET':
        token = request.args.get('token', '')
        if not token:
            return redirect(url_for('forgot_password'))
        return render_template('reset_password.html', token=token, error=error)

    # POST: validate inputs and token, then update password
    token = request.form.get('token', '')
    password = request.form.get('password', '').strip()
    confirm_password = request.form.get('confirm_password', '').strip()

    if not password or not confirm_password:
        applog.note("reset rejected: missing field", ok=False)
        error = "Both fields are required."
        return render_template('reset_password.html', token=token, error=error)

    if password != confirm_password:
        applog.note("reset rejected: passwords do not match", ok=False)
        error = "Passwords do not match."
        return render_template('reset_password.html', token=token, error=error)

    if not security.MIN_PASSWORD <= len(password) <= security.MAX_PASSWORD:
        applog.note("reset rejected: password too short or too long", ok=False)
        error = f"Password must be at least {security.MIN_PASSWORD} characters."
        return render_template('reset_password.html', token=token, error=error)

    # verify token: checks unused + within 15-min window, marks as used
    username = hasher.verify_reset_token(token)
    if username is None:
        applog.note("reset FAILED: invalid or expired token", ok=False)
        error = "This reset link is invalid or has expired."
        return render_template('reset_password.html', token=token, error=error)

    hasher.update_password(username, password)
    applog.note(f"password updated user={username!r}", ok=True)
    return redirect(url_for('login'))


@app.route('/logout')
def logout():
    user = session.pop('username', None)
    if user:
        applog.note(f"logout user={user!r}")
    return redirect(url_for('login'))

# root route
@app.route('/')
def index():
    if 'username' not in session:
        return redirect(url_for('info'))

    # UI switching
    ui_version = session.get('ui_version', 6)  # default = v6 (glass)

    # Mobile UI
    if is_mobile():
        if ui_version == 5:
            return render_template('editorial_mobile.html', username=session['username'])
        elif ui_version in (2, 3):     # OG has no mobile layout, falls back to classic
            return render_template('classic_mobile.html', username=session['username'])
        else:
            return render_template('glass_mobile.html', username=session['username'])

    if ui_version == 2:
        return render_template('og_desktop.html', username=session['username'])
    elif ui_version == 5:
        return render_template('editorial_desktop.html', username=session['username'])
    elif ui_version == 3:
        return render_template('classic_desktop.html', username=session['username'])

    return render_template('glass_desktop.html', username=session['username'])


# CALENDAR VIEW
# Single responsive template for both desktop + mobile; it just consumes the
# existing /tasks JSON endpoint, so no new backend data plumbing is needed.
@app.route('/calendar')
def calendar():
    if 'username' not in session:
        return redirect(url_for('info'))
    return render_template('calendar.html', username=session['username'])


# UI SWITCHING
@app.route('/switch/<int:switch_id>', methods=['GET'])
def switch_ui(switch_id):
    if 'username' not in session:
        return redirect(url_for('login'))

    if switch_id in (2, 3, 5, 6):
        session['ui_version'] = switch_id
        applog.note(f"theme -> v{switch_id}")

    return redirect(url_for('index'))



# what buildUserTzMetadata() in the pages sends. The key names are part of the prompt (llm_vendors.sysPrompt).
TZ_METADATA_KEYS = ('todaysDate (yyyy/mm/dd): ', 'current time: ', 'current day: ', 'user timezone: ', 'utc_offset_minutes')

def clean_tz_metadata(sent):
    if not isinstance(sent, dict):
        return {}
    return {key: sent[key] for key in TZ_METADATA_KEYS
            if (isinstance(sent.get(key), str) and len(sent[key]) <= 64)
            or (type(sent.get(key)) in (int, float) and abs(sent[key]) <= 24 * 60)}


@app.route('/tasks', methods=['GET', 'POST'])
def handle_tasks():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    username = session['username']
    if request.method == 'GET':
        taskList = tasks.get_all_tasks(username)
        if taskList is None:
            applog.note("tasks NOT loaded: db read failed", ok=False)
            return jsonify({'error': "Couldn't load your tasks"}), 500
        return jsonify(taskList)
    elif request.method == 'POST':
        task_data = request.get_json(silent=True)          # task ingest from desktop.html
        if not isinstance(task_data, dict):
            applog.note("task rejected: body is not a JSON object", ok=False)
            return jsonify({'error': 'Invalid task data'}), 400
        descriptionLenCheck = task_data.get('task_description') or ''
        if not isinstance(descriptionLenCheck, str) or len(descriptionLenCheck) > 200 or len(descriptionLenCheck)<10:
            applog.note(f"task rejected: input is {len(str(descriptionLenCheck))} chars (needs 10-200)", ok=False)
            return jsonify({'error': 'Task must be 10 to 200 characters'}), 410


        # only what the pages really send goes on to the LLM and the database: the known keys, short values
        task_data = {'task_description': descriptionLenCheck, 'color': task_data.get('color'),
                     'notif_time_offset': task_data.get('notif_time_offset', 0),
                     'notif_absolute_time': task_data.get('notif_absolute_time'),
                     'notif_at': task_data.get('notif_at'),
                     'reminder_display': task_data.get('reminder_display'),
                     'user_tz_metadata': clean_tz_metadata(task_data.get('user_tz_metadata'))}
        if security.take((f"tasks {username}", 30, MINUTE), (f"tasks today {username}", 1000, 24 * HOUR)) is None:
            applog.note("task rejected: too many in a short time", ok=False)
            return jsonify({'error': "That's a lot of tasks at once. Wait a minute and try again."}), 429

        # color + reminder parsed on frontend, passed alongside tz metadata
        color = colors.clean_color(task_data.get('color'))
        notif_time_offset = task_data.get('notif_time_offset', 0)
        notif_absolute_time = task_data.get('notif_absolute_time')
        reminder_display = task_data.get('reminder_display')

        # api call, response JSON from api call to be passed to tasks module
        try:
            apiResponse = api.postRequest(username, task_data, check=tasks.read_reply)
            task_id = tasks.add_task(username, apiResponse, task_data, color=color,
                                     notif_time_offset=notif_time_offset,
                                     notif_absolute_time=notif_absolute_time,
                                     reminder_display=reminder_display,
                                     notif_at=task_data['notif_at'])
        except api.LLMUnavailable:
            applog.note("task NOT saved: both LLM vendors failed or timed out", ok=False)
            return jsonify({'error': "Tasker couldn't process that right now, try again"}), 503
        except ValueError:
            # the reply itself holds task text, so it stays out of the log
            applog.note("task NOT saved: neither LLM's reply was usable (bad JSON or date)", ok=False)
            return jsonify({'error': "Couldn't work out a task from that, try rewording it"}), 502
        if task_id is None:
            applog.note("task NOT saved: db write failed", ok=False)
            return jsonify({'error': "Couldn't save the task, try again"}), 500

        reminder = f" (reminder {reminder_display})" if reminder_display else ""
        applog.note(f"task {task_id} added{reminder}", ok=True)
        return jsonify(task_id), 201

@app.route('/tasks/<int:task_id>', methods=['PUT'])
def edit_task(task_id):
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    username = session['username']

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid task data'}), 400

    # direct field edit (no LLM re-extraction): frontend sends resolved fields.
    task_name = str(data.get('task_name') or '').strip()
    task_description = str(data.get('task_description') or '').strip()
    if not task_name:
        applog.note(f"edit of task {task_id} rejected: no name", ok=False)
        return jsonify({'error': 'Task name is required'}), 400
    if len(task_name) > 150:
        applog.note(f"edit of task {task_id} rejected: name is {len(task_name)} chars", ok=False)
        return jsonify({'error': 'Task name too long (max 150 characters)'}), 400
    if len(task_description) > 200:
        applog.note(f"edit of task {task_id} rejected: description is {len(task_description)} chars", ok=False)
        return jsonify({'error': 'Description too long (max 200 characters)'}), 410

    task_time = data.get('task_time')              # "H:MM AM/PM" or null
    due_date = data.get('due_date')                # "DD Mon YYYY" or null
    color = colors.clean_color(data.get('color'))
    tz = data.get('user_tz_metadata', {})
    utc_offset_minutes = tz.get('utc_offset_minutes') if isinstance(tz, dict) else None
    tz_name = tz.get('user timezone: ') if isinstance(tz, dict) else None

    try:
        success = tasks.edit_task(username, task_id, task_name, task_time,
                                  task_description, due_date, color, utc_offset_minutes, tz_name)
    except ValueError:
        applog.note(f"edit of task {task_id} rejected: unreadable date or time", ok=False)
        return jsonify({'error': 'Invalid due date or time'}), 400
    if success:
        applog.note(f"task {task_id} edited" + ("" if due_date else " (no due date)"), ok=True)
        return jsonify({'message': 'Task updated successfully.'})
    applog.note(f"task {task_id} NOT edited: not found, or db write failed", ok=False)
    return jsonify({'error': 'Task not found.'}), 404


@app.route('/tasks/<int:task_id>', methods=['DELETE'])
def delete_task(task_id):
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    username = session['username']

    success = tasks.delete_task(username, task_id)
    if success:
        applog.note(f"task {task_id} deleted", ok=True)
        return jsonify({'message': 'Task deleted successfully.'})
    else:
        applog.note(f"task {task_id} NOT deleted: db write failed", ok=False)
        return jsonify({'error': 'Task not found.'}), 404

# --- Canvas calendar feed ---
# Saving only stores the link and flags it for syncing; the sync worker (logic/ics_sync.py, its own
# container) fetches and imports within ~30s. The page polls GET for progress. The link is a login
# token: it never goes in a log line or back to the browser.

@app.get('/canvas-feed')
def canvas_feed_status():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    status = tasks.get_ics_feed(session['username'])
    if status is None:
        return jsonify({'error': "Couldn't load your Canvas feed"}), 500
    return jsonify(status)


@app.post('/canvas-feed')
def canvas_feed_save():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    username = session['username']
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid request'}), 400
    try:
        url, host = ics_feed.validate_feed_url(data.get('url') if isinstance(data.get('url'), str) else '')
    except ics_feed.FeedURLError as e:
        applog.note("canvas feed rejected: not an allowed feed link", ok=False)
        return jsonify({'error': str(e)}), 400
    tz = data.get('tz')
    try:
        if not isinstance(tz, str) or not tz or len(tz) > 64:
            raise ValueError
        ZoneInfo(tz)
    except Exception:
        tz = 'America/Chicago'      # the browser didn't say; Tasker's home timezone
    result = tasks.save_ics_feed(username, url, host, tz)
    if result == "too_soon":
        applog.note("canvas feed NOT saved: saved another one seconds ago", ok=False)
        return jsonify({'error': "Wait a few seconds and try again."}), 429
    if result == "taken":
        applog.note("canvas feed NOT saved: link already connected to another account", ok=False)
        return jsonify({'error': "This link is already connected to another Tasker account."}), 409
    if result == "error":
        applog.note("canvas feed NOT saved: db write failed", ok=False)
        return jsonify({'error': "Couldn't save your feed, try again"}), 500
    applog.note(f"canvas feed {'unchanged (same working link)' if result == 'unchanged' else f'saved ({host}, {tz}), syncing'}", ok=True)
    return jsonify(tasks.get_ics_feed(username) or {'state': 'pending'})


@app.put('/canvas-feed/courses')
def canvas_course_color():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('course_key'), str):
        return jsonify({'error': 'Invalid request'}), 400
    color = colors.clean_color(data.get('color'))
    changed = tasks.set_course_color(session['username'], data['course_key'][:100], color)
    if changed is None:
        applog.note("course color NOT changed: no such course, or db write failed", ok=False)
        return jsonify({'error': "Couldn't change that course's color"}), 404
    applog.note(f"course color changed, {changed} task(s) recolored", ok=True)
    return jsonify({'recolored': changed})


@app.post('/canvas-feed/restore')
def canvas_restore():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    data = request.get_json(silent=True)
    import_id = data.get('id') if isinstance(data, dict) else None
    if not isinstance(import_id, int):
        return jsonify({'error': 'Invalid request'}), 400
    try:
        name = ics_sync.restore(session['username'], import_id)
    except Exception as e:
        applog.event('db', f"restore of canvas import {import_id} failed: {e}", 'error')
        name = None
    if name is None:
        applog.note(f"canvas assignment {import_id} NOT restored (gone, past due, or not yours)", ok=False)
        return jsonify({'error': "Couldn't restore that one, it may be past due or gone from Canvas"}), 404
    applog.note(f"canvas assignment {import_id} restored", ok=True)
    return jsonify({'ok': True})


@app.delete('/canvas-feed')
def canvas_feed_remove():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    if not tasks.remove_ics_feed(session['username']):
        applog.note("canvas feed NOT removed: db write failed", ok=False)
        return jsonify({'error': "Couldn't remove your feed, try again"}), 500
    applog.note("canvas feed removed (imported tasks kept)", ok=True)
    return jsonify({'state': 'none'})


# the current task parser (active LLM vendor) and its latest ping time; the glass dashboard shows it as a tiny logo
@app.get('/vendor')
def active_vendor():
    # every open glass dashboard polls this every 10s; log who is asking (browser, OS, address)
    client = f"{applog.visitor(referer=False)} · {applog.client_ip()}"
    if 'username' not in session:
        applog.note(client, ok=False)
        return jsonify({'error': 'Not authenticated'}), 401
    status = api.get_vendor_status()
    latency = "no reply" if status['ping_failed'] else f"{status['latency']:.2f}s" if status['latency'] is not None else "no ping yet"
    applog.note(f"{status['vendor']} {latency} · {client}")
    return jsonify(status)

# --- Push Notification Endpoints ---

@app.get('/push/vapid-public-key')
def vapid_public_key():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    return jsonify({'public_key': VAPID_PUBLIC_KEY})

@app.post('/push/subscribe')
def push_subscribe():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    username = session['username']
    data = request.get_json()
    if not isinstance(data, dict) or not isinstance(data.get('keys'), dict) or not security.valid_push_endpoint(data.get('endpoint')):
        applog.note("push subscription rejected: not a push service address", ok=False)
        return jsonify({'error': 'Invalid subscription data'}), 400

    endpoint = data['endpoint']
    p256dh = data['keys'].get('p256dh', '')
    auth = data['keys'].get('auth', '')

    if not all(isinstance(k, str) and 0 < len(k) <= 200 for k in (p256dh, auth)):
        return jsonify({'error': 'Missing p256dh or auth keys'}), 400

    success = tasks.save_push_subscription(username, endpoint, p256dh, auth)
    if success:
        applog.note("push notifications enabled on this device", ok=True)
        return jsonify({'ok': True}), 201
    applog.note("push subscription NOT saved", ok=False)
    return jsonify({'error': 'Failed to save subscription'}), 500

@app.post('/push/unsubscribe')
def push_unsubscribe():
    if 'username' not in session:
        return jsonify({'error': 'Not authenticated'}), 401
    username = session['username']
    data = request.get_json()
    if not data or not data.get('endpoint'):
        return jsonify({'error': 'Missing endpoint'}), 400

    tasks.delete_push_subscription(username, data['endpoint'])
    applog.note("push notifications disabled on this device")
    return jsonify({'ok': True})


# both show up on the request line with the caller's IP (see applog.py)
@app.errorhandler(404)
def not_found(e):
    return ("Not Found", 404)

@app.errorhandler(405)
def method_not_allowed(e):
    return ("Method Not Allowed", 405)



if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0')
