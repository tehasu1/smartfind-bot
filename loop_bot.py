"""
SmartFind Bot (loop_bot.py)

- Scans SmartFind every ~minute and sends a push for every NEW job (toggle on dashboard)
- Fights (auto-accepts) only jobs that meet your parameters, with a separate push
- Combat mode keeps retrying through "someone is being called" locks until the job is won or gone
- Web dashboard (password protected) to change settings live, stored in Upstash Redis
- /status page shows when the last scan ran
"""
import os
import re
import ssl
import json
import time
import secrets
import signal
import threading
import http.client
import urllib.parse
from datetime import datetime, timedelta
from html import escape

import uvicorn
from fastapi import FastAPI, Form, Depends, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

try:
    from zoneinfo import ZoneInfo
    PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:
    PACIFIC = None


def now_pacific():
    """Current Pacific time as a naive datetime (handles PST/PDT)."""
    if PACIFIC:
        return datetime.now(PACIFIC).replace(tzinfo=None)
    return datetime.utcnow() - timedelta(hours=8)


# ==========================================
# 🛠️ SELF-HEALING (browser crash recovery)
# ==========================================
def kill_leftover_browsers():
    """Kills any Chromium processes left behind by a crashed scan (only call between scans)."""
    killed = 0
    me = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or int(entry) in (me, os.getppid()):
            continue
        try:
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="ignore")
            if "chrome-linux" in cmd or "headless_shell" in cmd or "chromium" in cmd:
                os.kill(int(entry), signal.SIGKILL)
                killed += 1
        except Exception:
            continue
    if killed:
        print(f"   🧹 Cleaned up {killed} leftover browser process(es)")


def reap_zombies():
    """Clears finished child processes so they don't pile up (only call between scans)."""
    try:
        while True:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                break
    except ChildProcessError:
        pass
    except Exception:
        pass


def is_browser_crash(error):
    text = str(error).lower()
    return any(k in text for k in (
        "crashed", "target closed", "browser has been closed",
        "browser closed", "connection closed", "has been closed",
    ))


def restart_bot(reason):
    """Exits the program so Railway starts a fresh copy."""
    print(f"🔄 Restarting bot: {reason}")
    send_push(f"🔄 Bot is restarting itself: {reason}", title="Bot Restart")
    time.sleep(2)
    os._exit(1)


# ==========================================
# ⚙️ CONFIGURATION & ENVIRONMENT
# ==========================================
load_dotenv()
SF_USERNAME = os.getenv("SF_USERNAME")
SF_PASSWORD = os.getenv("SF_PASSWORD")
PUSHOVER_USER = os.getenv("PUSHOVER_USER")
PUSHOVER_TOKEN = os.getenv("PUSHOVER_TOKEN")
DASH_PASSWORD = os.getenv("DASH_PASSWORD", "")

REDIS_URL = os.getenv("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN")

LOGIN_URL = "https://westcontracosta.eschoolsolutions.com/logOnInitAction.do"
ACTIVE_URL = "https://westcontracosta.eschoolsolutions.com/ui/#/substitute/jobs/active"
AVAILABLE_URL = "https://westcontracosta.eschoolsolutions.com/ui/#/substitute/jobs/available"

# --- 🎛️ CONTROL PANEL (things you edit in code) ---
AUTO_ACCEPT_ENABLED = True
RETRY_LOST_FIGHTS = False      # True = try again on later scans if a fight is lost but the job is still listed
CYCLE_SLEEP_SECONDS = 60
KNOWN_JOBS_REDIS_KEY = "known_jobs_v1"

# --- ⚔️ Combat loop settings ---
COMBAT_MAX_SECONDS = 300       # keep fighting one job for up to 5 minutes
COMBAT_RETRY_DELAY = 0.4       # seconds between clicks (about 2-3 per second, like mashing by hand)
COMBAT_REFRESH_SECONDS = 45    # reload the list now and then in case it's stale (0 = never)

CONFIRM_SELECTOR = "button:has-text('Confirm')"
MODAL_SELECTOR = "[role='dialog'], mat-dialog-container, .modal.show, .modal-dialog, .cdk-overlay-pane"
# Words that mean "job is locked right now" if SmartFind uses a native browser alert.
BLOCKED_HINTS = ("being called", "currently", "unavailable", "not available",
                 "under review", "in the process", "another")
LAST_DIALOG = {"time": 0.0, "text": ""}

# Permanent blackout dates (MM/DD/YYYY). Day-to-day dates are set on the dashboard instead.
MANUAL_BLACKOUT_DATES = []
NOTIFY_ONLY_DATES = []         # dates you want alerts for but never auto-accept

# Verify these match how SmartFind displays each school name.
TARGET_HIGH_SCHOOLS = [
    "EL CERRITO",
    "RICHMOND HIGH",
    "PINOLE",
    "KENNEDY",
    "DE ANZA",
    "HERCULES HIGH",
]
# Jobs containing these words are NOT treated as target schools
# (stops "Pinole Middle" / "Kennedy Elementary" from matching).
# Exception: middle school SP ED jobs, which are always targets.
EXCLUDE_KEYWORDS = ["ELEMENTARY", "MIDDLE", "K-8"]

AUTO_ACCEPT_MIN_HOURS = 4.5
AUTO_ACCEPT_MAX_HOURS = 9.0

LOGIN_FAIL_COUNT = 0
CONSECUTIVE_ERRORS = 0
UNREADABLE_SCANS = 0
CRASH_STREAK = 0
LAST_HEARTBEAT_DATE = None
STATE = {"last_scan": "never", "last_result": "not run yet"}

# ==========================================
# 🗄️ LIVE SETTINGS (Upstash Redis, or memory if not configured)
# ==========================================
DEFAULTS = {"combat_mode": "False", "notify_all": "True", "blackout_dates": ""}

if REDIS_URL and REDIS_TOKEN:
    from upstash_redis import Redis
    db = Redis(url=REDIS_URL, token=REDIS_TOKEN)
else:
    db = None

_local_store = dict(DEFAULTS)
_last_good = dict(DEFAULTS)
_memory_known_jobs = set()


def _read_setting(key):
    if db:
        value = db.get(key)
        return DEFAULTS[key] if value is None else str(value)
    return _local_store[key]


def get_config():
    """Returns (enforce_24h, notify_all_jobs, blackout_dates_list)."""
    global _last_good
    try:
        cfg = {k: _read_setting(k) for k in DEFAULTS}
        _last_good = cfg
    except Exception as e:
        print(f"⚠️ Settings read failed, using last known settings: {e}")
        cfg = _last_good
    enforce_24h = cfg["combat_mode"].strip().lower() == "true"
    notify_all = cfg["notify_all"].strip().lower() == "true"
    dates = [d.strip() for d in cfg["blackout_dates"].split(",") if d.strip()]
    return enforce_24h, notify_all, dates


def save_settings(combat, notify_all, blackouts):
    values = {"combat_mode": combat, "notify_all": notify_all, "blackout_dates": blackouts}
    if db:
        for key, value in values.items():
            db.set(key, value)
    else:
        _local_store.update(values)


def load_known_jobs():
    if db:
        try:
            raw = db.get(KNOWN_JOBS_REDIS_KEY)
            if raw:
                parsed = json.loads(raw) if isinstance(raw, str) else raw
                if isinstance(parsed, list):
                    return set(str(x) for x in parsed)
        except Exception as e:
            print(f"   ⚠️ Could not load known_jobs from Redis: {e}")
    return set(_memory_known_jobs)


def save_known_jobs(known_set):
    global _memory_known_jobs
    _memory_known_jobs = set(known_set)
    if db:
        try:
            db.set(KNOWN_JOBS_REDIS_KEY, json.dumps(sorted(known_set)), ex=86400)
        except Exception as e:
            print(f"   ⚠️ Could not save known_jobs to Redis: {e}")


def normalize_dates(text):
    """Cleans user input into 'MM/DD/YYYY, MM/DD/YYYY' (pads 12/5/2026 -> 12/05/2026)."""
    out = []
    for token in re.split(r"[,\s;]+", text or ""):
        token = token.strip()
        if not token:
            continue
        try:
            d = datetime.strptime(token, "%m/%d/%Y").strftime("%m/%d/%Y")
        except ValueError:
            print(f"⚠️ Ignoring invalid blackout date: {token}")
            continue
        if d not in out:
            out.append(d)
    return ", ".join(out)


# ==========================================
# 🌐 FASTAPI WEB DASHBOARD
# ==========================================
app = FastAPI()
security = HTTPBasic()


def require_auth(creds: HTTPBasicCredentials = Depends(security)):
    if not DASH_PASSWORD:
        raise HTTPException(
            status_code=503,
            detail="Set DASH_PASSWORD in Railway Variables to use the dashboard.",
        )
    if not secrets.compare_digest(creds.password.encode(), DASH_PASSWORD.encode()):
        raise HTTPException(
            status_code=401,
            detail="Wrong password",
            headers={"WWW-Authenticate": "Basic"},
        )


HTML_TEMPLATE = """
<!DOCTYPE html>
<html>
<head>
    <title>Sub Bot Control Center</title>
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #0f172a; color: #f8fafc; padding: 2rem; display: flex; justify-content: center; }
        .card { background: #1e293b; padding: 2rem; border-radius: 12px; width: 100%; max-width: 450px; box-shadow: 0 4px 20px rgba(0,0,0,0.5); }
        h2 { margin-top: 0; color: #38bdf8; }
        label { display: block; margin-top: 1.5rem; font-weight: 600; color: #94a3b8; }
        select, input[type="text"] { width: 100%; padding: 0.75rem; margin-top: 0.5rem; background: #0f172a; border: 1px solid #334155; color: white; border-radius: 6px; font-size: 1rem; box-sizing: border-box; }
        button { margin-top: 2rem; width: 100%; background: #0284c7; color: white; border: none; padding: 0.75rem; border-radius: 6px; font-size: 1rem; font-weight: bold; cursor: pointer; }
        button:hover { background: #0369a1; }
        .note { font-size: 0.85rem; color: #64748b; margin-top: 0.5rem; }
        .status { font-size: 0.85rem; color: #94a3b8; margin-top: 1.5rem; border-top: 1px solid #334155; padding-top: 1rem; }
    </style>
</head>
<body>
    <div class="card">
        <h2>Sub Bot Control Center</h2>
        <form method="POST" action="/update">
            <label for="combat">24-Hour Rule</label>
            <select name="combat" id="combat">
                <option value="False" {{C_OFF}}>OFF: accept anything, including same-day</option>
                <option value="True" {{C_ON}}>ON: only accept jobs 24h+ away</option>
            </select>
            <div class="note">When ON, the bot will not auto-accept jobs inside the 24-hour window.</div>

            <label for="notify_all">All-Jobs Notifications</label>
            <select name="notify_all" id="notify_all">
                <option value="True" {{N_ON}}>ON: alert me to every new job</option>
                <option value="False" {{N_OFF}}>OFF: only combat alerts</option>
            </select>
            <div class="note">Combat mode alerts always send, whatever this is set to.</div>

            <label for="blackouts">Blackout Dates (comma separated)</label>
            <input type="text" name="blackouts" id="blackouts" value="{{BLACKOUTS}}" placeholder="12/15/2026, 12/16/2026">
            <div class="note">Format: MM/DD/YYYY</div>

            <button type="submit">Save Changes</button>
        </form>
        <div class="status">{{STATUS}}</div>
    </div>
</body>
</html>
"""


def render_dashboard():
    enforce_24h, notify_all, dates = get_config()
    page = HTML_TEMPLATE
    page = page.replace("{{C_OFF}}", "" if enforce_24h else "selected")
    page = page.replace("{{C_ON}}", "selected" if enforce_24h else "")
    page = page.replace("{{N_OFF}}", "" if notify_all else "selected")
    page = page.replace("{{N_ON}}", "selected" if notify_all else "")
    page = page.replace("{{BLACKOUTS}}", escape(", ".join(dates), quote=True))
    page = page.replace(
        "{{STATUS}}",
        escape(f"Last scan: {STATE['last_scan']} · {STATE['last_result']}"),
    )
    return page


@app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_auth)])
def index():
    return render_dashboard()


@app.post("/update", dependencies=[Depends(require_auth)])
def update_settings(
    combat: str = Form("False"),
    notify_all: str = Form("True"),
    blackouts: str = Form(""),
):
    save_settings(combat, notify_all, normalize_dates(blackouts))
    return RedirectResponse("/", status_code=303)


@app.get("/status", response_class=PlainTextResponse, dependencies=[Depends(require_auth)])
def status():
    return f"Last scan: {STATE['last_scan']}\nResult: {STATE['last_result']}\n"


# ==========================================
# 📟 NOTIFICATION SYSTEM
# ==========================================
def send_push(message, title="SmartFind Bot"):
    try:
        context = ssl._create_unverified_context()
        conn = http.client.HTTPSConnection("api.pushover.net:443", context=context, timeout=15)
        payload = urllib.parse.urlencode({
            "token": PUSHOVER_TOKEN,
            "user": PUSHOVER_USER,
            "message": message[:1000],
            "title": title,
        })
        conn.request("POST", "/1/messages.json", payload,
                     {"Content-type": "application/x-www-form-urlencoded"})
        resp = conn.getresponse()
        if resp.status != 200:
            print(f"   ⚠️ Pushover returned {resp.status}: {resp.read()[:200]}")
    except Exception as e:
        print(f"   ⚠️ Push failed: {e}")


def send_push_chunked(header, lines, limit=900):
    """Pushover caps messages at ~1024 chars, so split long lists."""
    chunk = header
    for line in lines:
        if len(chunk) + len(line) + 1 > limit:
            send_push(chunk)
            chunk = header + " (cont.)"
        chunk += "\n" + line
    send_push(chunk)


# ==========================================
# 🛡️ RULES & LOGIC
# ==========================================
def is_target_school(clean_msg):
    msg_upper = clean_msg.upper()
    if "MIDDLE" in msg_upper and "SP ED" in msg_upper:
        return True
    if any(word in msg_upper for word in EXCLUDE_KEYWORDS):
        return False
    return any(school in msg_upper for school in TARGET_HIGH_SCHOOLS)


def check_24h_rule(job_date_str, enforce_24h):
    """True = OK to auto-accept."""
    if not enforce_24h:
        return True
    try:
        job_dt = datetime.strptime(job_date_str, "%m/%d/%Y")
        if (job_dt - now_pacific()).total_seconds() < 86400:
            return False
        return True
    except Exception:
        return False


def combat_skip_reason(job, blocked_dates, enforce_24h):
    """None = fight for it. Otherwise a short reason it is notify-only."""
    date_str, duration, msg = job["date"], job["duration"], job["msg"]
    if date_str in blocked_dates:
        return "blackout date"
    try:
        datetime.strptime(date_str, "%m/%d/%Y")
    except ValueError:
        return "unreadable date"
    if not is_target_school(msg):
        return "not a target school"
    if duration > AUTO_ACCEPT_MAX_HOURS:
        return "too long"
    if duration < AUTO_ACCEPT_MIN_HOURS:
        return "too short"
    if date_str in NOTIFY_ONLY_DATES:
        return "notify-only date"
    if not check_24h_rule(date_str, enforce_24h):
        return "inside 24h rule"
    return None


def get_row_locators(page):
    """Every table row on the page (plain <tr> rows plus Angular-style rows)."""
    return page.locator("tr, [role='row'], mat-row").all()


def print_row_diagnostics(page, state):
    """Prints what the page actually contains when no job rows could be read."""
    try:
        print(f"   📄 No job rows parsed (page state: {state}, url: {page.url})")
        for label, sel in [("tr", "tr"), ("tbody tr", "tbody tr"),
                           ("role=row", "[role='row']"), ("mat-row", "mat-row")]:
            try:
                print(f"      count {label}: {page.locator(sel).count()}")
            except Exception:
                pass
        for i, row in enumerate(page.locator("tr").all()[:6]):
            try:
                txt = row.inner_text().replace("\n", " | ")[:140]
                print(f"      tr[{i}] visible={row.is_visible()}: {txt}")
            except Exception:
                pass
        body = page.locator("body").inner_text().replace("\n", " ")
        print(f"      body[350:1100]: {body[350:1100]}")
    except Exception as e:
        print(f"   ⚠️ Diagnostics failed: {e}")


def get_active_jobs_and_dates(page, dynamic_blackouts):
    """Returns (blocked_dates, active_job_msgs, from_page_count)."""
    blocked = set(dynamic_blackouts) | set(MANUAL_BLACKOUT_DATES)
    active_msgs = set()
    from_page = 0
    try:
        try:
            page.goto(ACTIVE_URL, wait_until="networkidle", timeout=30000)
        except Exception:
            print("   ⚠️ Active jobs page was slow; reading it anyway.")
        time.sleep(3)
        found = set()
        for row in get_row_locators(page):
            try:
                if not row.is_visible():
                    continue
                found.update(re.findall(r"\d{2}/\d{2}/\d{4}", row.inner_text()))
                msg, _, _ = parse_row_to_clean_string(row)
                if msg:
                    active_msgs.add(msg)
            except Exception:
                continue
        from_page = len(found)
        blocked |= found
    except Exception as e:
        print(f"   ⚠️ Could not read active jobs page: {e}")
    return blocked, active_msgs, from_page


# ==========================================
# 🤖 BROWSER ACTIONS
# ==========================================
def parse_row_to_clean_string(row_element):
    if not row_element.is_visible():
        return None, None, 0
    raw_text = row_element.inner_text()
    text_list = raw_text.split("\n")
    clean_items = [item.strip() for item in text_list if item.strip()]
    clean_items = [x for x in clean_items if x not in ["Decline", "Accept", "Details", "Select", "Apply"]]
    if not clean_items:
        return None, None, 0
    full_string = " ".join(clean_items)

    # Must contain a real job date (MM/DD/YYYY) and not be the table header row
    date_match = re.search(r"\d{2}/\d{2}/\d{4}", full_string)
    if not date_match:
        return None, None, 0
    date_str = date_match.group(0)

    time_matches = re.findall(r"\d{1,2}:\d{2}\s?[aApP][mM]", full_string)
    time_display = ""
    duration = 0.0

    if len(time_matches) >= 2:
        try:
            fmt = "%I:%M %p"
            t1 = datetime.strptime(time_matches[0].strip().upper(), fmt)
            t2 = datetime.strptime(time_matches[-1].strip().upper(), fmt)
            duration = (t2 - t1).total_seconds() / 3600.0
            if duration < 0:
                duration += 24.0
            time_display = f"{time_matches[0].strip()} - {time_matches[-1].strip()}"
        except Exception:
            duration = 0.0
    elif len(time_matches) == 1:
        time_display = time_matches[0]

    content_items = []
    for x in clean_items:
        if date_str in x:
            continue
        if any(tm in x for tm in time_matches):
            continue
        if x in ["Wednesday", "Thursday", "Friday", "Monday", "Tuesday", "Saturday", "Sunday"]:
            continue
        content_items.append(x)

    formatted_msg = f"📅 {date_str}"
    if content_items:
        formatted_msg += f" | 🏫 {' / '.join(content_items[:4])}"
    if time_display:
        formatted_msg += f" | ⏰ {time_display}"

    return formatted_msg, date_str, duration


def find_row(page, msg):
    """Re-locates a job's row by its text, so we never click a row that shifted position."""
    try:
        for row in get_row_locators(page):
            try:
                row_msg, _, _ = parse_row_to_clean_string(row)
            except Exception:
                continue
            if row_msg == msg:
                return row
    except Exception:
        pass
    return None


# ---------------- Combat helpers ----------------
def handle_dialog(dialog):
    """Remembers native browser alerts (and accepts them) so combat can read them."""
    LAST_DIALOG["time"] = time.time()
    LAST_DIALOG["text"] = dialog.message or ""
    try:
        dialog.accept()
    except Exception:
        pass


def visible_modal_text(page):
    """Text of the first visible popup, or '' if there isn't one."""
    try:
        modal = page.locator(MODAL_SELECTOR).first
        if modal.is_visible():
            return modal.inner_text(timeout=1000).strip()
    except Exception:
        pass
    return ""


def dismiss_popup(page):
    """Closes a 'someone is being called' style popup so the next click lands on the page."""
    try:
        btn = page.locator(
            "[role='dialog'] button:has-text('OK'), [role='dialog'] button:has-text('Close'), "
            "[role='dialog'] button:has-text('Cancel'), [role='dialog'] button:has-text('Dismiss'), "
            ".modal button:has-text('OK'), .modal button:has-text('Close'), "
            "mat-dialog-container button:has-text('OK'), mat-dialog-container button:has-text('Close')"
        ).first
        if btn.is_visible():
            btn.click(force=True, timeout=1500)
            return
    except Exception:
        pass
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass


def looks_successful(page):
    try:
        return "success" in page.locator("body").inner_text().lower()
    except Exception:
        return False


def locate_job(page, row, msg):
    """Cheap check first (parses ONE row); scans the whole table only if the row moved."""
    if row is not None:
        try:
            current, _, _ = parse_row_to_clean_string(row)
            if current == msg:
                return row
        except Exception:
            pass
    return find_row(page, msg)


def click_accept(row):
    accept_btn = row.locator("button:has-text('Accept'), a:has-text('Accept'), [aria-label*='Accept' i]").first
    if accept_btn.is_visible():
        accept_btn.click(force=True, timeout=2500)
        return
    cell = row.locator("td, [role='cell'], mat-cell").last
    icon = cell.locator("svg, i, span, img, a, button").first
    if icon.is_visible():
        icon.click(force=True, timeout=2500)
    else:
        cell.click(force=True, timeout=2500)


def wait_for_outcome(page, since, timeout=2.5):
    """
    After clicking Accept, report what the page did, polling every 0.1s:
      'confirm'  -> the Confirm window opened
      'blocked'  -> a popup (e.g. 'someone is being called') appeared instead
      'won'      -> a success message appeared
      'nothing'  -> no visible reaction
    """
    end = time.time() + timeout
    while time.time() < end:
        if LAST_DIALOG["time"] >= since:
            text = LAST_DIALOG["text"]
            if "success" in text.lower():
                return "won", text
            if any(h in text.lower() for h in BLOCKED_HINTS):
                return "blocked", text
        try:
            if page.locator(CONFIRM_SELECTOR).first.is_visible():
                return "confirm", ""
        except Exception:
            pass
        text = visible_modal_text(page)
        if text:
            if "success" in text.lower():
                return "won", text
            return "blocked", text
        time.sleep(0.1)
    return "nothing", ""


def wait_after_confirm(page, row, job_msg, timeout=15):
    """After clicking Confirm: 'won', 'blocked' (locked popup appeared), or 'unknown'."""
    clicked_at = time.time()
    end = clicked_at + timeout
    while time.time() < end:
        if looks_successful(page):
            return "won", ""
        if LAST_DIALOG["time"] >= clicked_at and any(h in LAST_DIALOG["text"].lower() for h in BLOCKED_HINTS):
            return "blocked", LAST_DIALOG["text"]
        try:
            confirm_open = page.locator(CONFIRM_SELECTOR).first.is_visible()
        except Exception:
            confirm_open = False
        if not confirm_open:
            text = visible_modal_text(page)
            if text:
                return "blocked", text
            if locate_job(page, row, job_msg) is None:
                return "won", ""
        time.sleep(0.4)
    return "unknown", ""


# ---------------- The combat loop ----------------
def attempt_auto_accept(page, job_msg):
    print("   ⚔️ ENGAGING COMBAT MODE (retrying through 'being called' locks)...")
    start = time.time()
    last_refresh = start
    attempt = 0
    popups_logged = 0
    row = find_row(page, job_msg)

    try:
        while time.time() - start < COMBAT_MAX_SECONDS:
            attempt += 1

            # Occasionally reload the list in case the page is showing stale data
            if COMBAT_REFRESH_SECONDS and time.time() - last_refresh > COMBAT_REFRESH_SECONDS:
                last_refresh = time.time()
                try:
                    page.reload(wait_until="domcontentloaded")
                    wait_for_jobs_page(page)
                    time.sleep(2)
                except Exception:
                    pass
                row = None

            # Still listed? (cheap check; full scan only if the row moved)
            row = locate_job(page, row, job_msg)
            if row is None:
                if looks_successful(page):
                    return "WON"
                print("      ❌ Job is no longer listed (taken or filled).")
                return "LOST"

            clicked_at = time.time()
            try:
                click_accept(row)
            except Exception:
                row = None
                time.sleep(COMBAT_RETRY_DELAY)
                continue

            outcome, text = wait_for_outcome(page, clicked_at)

            if outcome == "won":
                print("      ✨ SUCCESS! Confirmation message seen.")
                return "WON"

            if outcome == "blocked":
                if popups_logged < 5:
                    print(f"      🔒 Locked (attempt {attempt}): {text[:150]!r}")
                    popups_logged += 1
                dismiss_popup(page)
                time.sleep(COMBAT_RETRY_DELAY)
                continue

            if outcome == "confirm":
                print(f"      👉 Confirm window open (attempt {attempt}). Clicking Confirm...")
                try:
                    page.locator(CONFIRM_SELECTOR).first.click(force=True, timeout=2000)
                except Exception:
                    continue
                result, text = wait_after_confirm(page, row, job_msg)
                if result == "won":
                    print("      ✨ SUCCESS! Job accepted.")
                    return "WON"
                if result == "blocked":
                    if popups_logged < 5:
                        print(f"      🔒 Locked after Confirm (attempt {attempt}): {text[:150]!r}")
                        popups_logged += 1
                    dismiss_popup(page)
                time.sleep(COMBAT_RETRY_DELAY)
                continue

            # outcome == "nothing": the click opened nothing, so try again
            time.sleep(COMBAT_RETRY_DELAY)

        print(f"      ❌ Gave up after {COMBAT_MAX_SECONDS}s ({attempt} attempts).")
        return "LOST"

    except Exception as fatal_error:
        print(f"      🔴 FATAL COMBAT CRASH: {fatal_error}")
        return f"CRASH: {fatal_error}"


# ---------------- Login & page loading ----------------
def do_login(page):
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_selector("#userId", timeout=15000)
    except Exception:
        pass  # form may live inside a frame; handled below

    time.sleep(1)

    user_selectors = [
        "#userId",
        "input[name='userId']",
        "input[id*='user' i]",
        "input[placeholder*='Access' i]",
        "input[type='text']",
    ]
    pin_selectors = [
        "#userPin",
        "input[name='userPin']",
        "input[id*='pin' i]",
        "input[type='password']",
    ]

    targets = [page] + list(page.frames)
    for target in targets:
        for u_sel in user_selectors:
            for p_sel in pin_selectors:
                try:
                    u_box = target.locator(u_sel).first
                    p_box = target.locator(p_sel).first
                    if u_box.is_visible() and p_box.is_visible():
                        u_box.fill(SF_USERNAME, timeout=3000)
                        p_box.fill(SF_PASSWORD, timeout=3000)
                        p_box.press("Enter")
                        return True
                except Exception:
                    continue

    try:
        title = page.title()
        body_snippet = page.locator("body").inner_text(timeout=3000)[:250].replace("\n", " ")
        print(f"   🔍 Login debug | URL: {page.url} | Title: {title} | Text: {body_snippet}")
    except Exception as e:
        print(f"   🔍 Login debug failed ({page.url}): {e}")
    return False


def ensure_available_jobs_page(page):
    """Clicks the Available Jobs tab in Angular so SmartFind actually switches views."""
    try:
        avail_tab = page.locator(
            "a[href*='/jobs/available'], button:has-text('Available Jobs'), a:has-text('Available Jobs')"
        ).first
        if avail_tab.is_visible():
            avail_tab.click(timeout=5000)
            time.sleep(2)
    except Exception:
        pass

    if "/jobs/available" not in page.url.lower():
        page.goto(AVAILABLE_URL, wait_until="domcontentloaded", timeout=60000)
        for _ in range(15):
            if "/jobs/available" in page.url.lower():
                break
            time.sleep(1)

    return "/jobs/available" in page.url.lower()


def parse_job_rows(page):
    """Every readable job row currently on the page."""
    out, seen = [], set()
    for row in get_row_locators(page):
        try:
            msg, date_str, duration = parse_row_to_clean_string(row)
        except Exception:
            continue
        if msg and msg not in seen:
            seen.add(msg)
            out.append({"msg": msg, "date": date_str, "duration": duration})
    return out


def load_available_jobs(page, active_job_msgs):
    """
    Waits for the real Available Jobs list. SmartFind can keep showing the old
    'My current / active jobs' table for a while after the tab switches, so rows that
    match your active jobs don't count as loaded.
    Returns (state, jobs): state is 'empty', 'rows', or 'stale'.
    """
    for attempt in (1, 2):
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        for _ in range(12):
            try:
                text = page.locator("body").inner_text().lower()
            except Exception:
                text = ""
            if "there are no jobs available" in text or "no jobs found" in text:
                return "empty", []
            fresh = [j for j in parse_job_rows(page) if j["msg"] not in active_job_msgs]
            if fresh:
                return "rows", fresh
            time.sleep(1.5)
        print(f"   ⚠️ Page still shows only your active jobs (try {attempt}); reloading...")
        try:
            page.reload(wait_until="domcontentloaded")
        except Exception:
            pass
        time.sleep(3)
    return "stale", []


def wait_for_jobs_page(page, timeout=25):
    """Waits for SmartFind's Angular table to finish loading rows or an empty state."""
    for _ in range(timeout):
        try:
            text = page.locator("body").inner_text().lower()
            if "there are no jobs available" in text or "no jobs found" in text:
                return "empty"
            # Strip the top profile expiration banner and current timestamp before checking rows
            body_clean = re.sub(r"you have the following dates on your profile:.*?expires\.", "", text, flags=re.S)
            body_clean = re.sub(r"job search\s+[a-z]+\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}\s+[ap]m", "", body_clean)
            if re.search(r"\d{2}/\d{2}/\d{4}", body_clean) and re.search(r"\d{1,2}:\d{2}\s?[ap]m", body_clean):
                return "rows"
        except Exception:
            pass
        time.sleep(1)
    return "unknown"


# ==========================================
# 🚀 MAIN LOOP
# ==========================================
def run_check(known_jobs):
    global LOGIN_FAIL_COUNT, LAST_HEARTBEAT_DATE, CONSECUTIVE_ERRORS, UNREADABLE_SCANS, CRASH_STREAK

    enforce_24h, notify_all, dynamic_blackouts = get_config()
    now = now_pacific()

    if now.hour == 6 and now.minute < 5:
        today_str = now.strftime("%Y-%m-%d")
        if LAST_HEARTBEAT_DATE != today_str:
            send_push("🟢 Daily Heartbeat: Bot is active and scanning.", title="System Status")
            LAST_HEARTBEAT_DATE = today_str

    print(f"[{now.strftime('%I:%M %p')}] 🚀 Scanning SmartFind... (24h rule: {enforce_24h}, notify all: {notify_all})")
    STATE["last_scan"] = now.strftime("%b %d, %I:%M %p")
    STATE["last_result"] = "scan started"

    with sync_playwright() as p:
        browser = None
        context = None
        try:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--no-zygote",
                ],
            )
            context = browser.new_context(
                viewport={"width": 1280, "height": 800},
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            page = context.new_page()
            page.set_default_timeout(20000)
            page.on("dialog", handle_dialog)

            # ---- Login ----
            if not do_login(page):
                LOGIN_FAIL_COUNT += 1
                STATE["last_result"] = "login failed"
                print(f"   ❌ Login failed ({LOGIN_FAIL_COUNT}/5)")
                if LOGIN_FAIL_COUNT >= 5:
                    send_push("🔴 CRITICAL: Bot cannot login (5 failures). Check password or site.", title="Login Error")
                    LOGIN_FAIL_COUNT = 0
                return

            LOGIN_FAIL_COUNT = 0
            CRASH_STREAK = 0
            try:
                page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass
            time.sleep(5)
            print(f"   🔐 After login: {page.url}")

            # ---- Dates you can't take ----
            blocked_dates, active_job_msgs, from_page = get_active_jobs_and_dates(page, dynamic_blackouts)
            print(f"   🚫 {len(blocked_dates)} blocked dates "
                  f"({len(dynamic_blackouts)} dashboard, {from_page} found on Active Jobs page)")

            # ---- Available jobs ----
            on_avail = ensure_available_jobs_page(page)
            if not on_avail:
                print(f"   ⚠️ Expected /jobs/available but ended up on {page.url}; skipping scan to avoid reading active jobs.")
                STATE["last_result"] = "skipped (not on available jobs)"
                return

            state, jobs = load_available_jobs(page, active_job_msgs)

            if state == "empty":
                known_jobs.clear()
                save_known_jobs(known_jobs)
                STATE["last_result"] = "no jobs available"
                CONSECUTIVE_ERRORS = 0
                UNREADABLE_SCANS = 0
                print("   📭 No jobs available.")
                return

            if state == "stale":
                UNREADABLE_SCANS += 1
                STATE["last_result"] = "available jobs list did not load"
                if UNREADABLE_SCANS <= 3 or UNREADABLE_SCANS % 20 == 0:
                    print_row_diagnostics(page, state)
                if UNREADABLE_SCANS == 3:
                    send_push("⚠️ Bot can open the job page but is not reading any jobs. Check the Railway logs.",
                              title="Bot Warning")
                return

            UNREADABLE_SCANS = 0

            new_jobs = [j for j in jobs if j["msg"] not in known_jobs]
            print(f"   📋 {len(jobs)} jobs on page, {len(new_jobs)} new")

            # 1) Notify about EVERY new job, any school (toggle on dashboard)
            if notify_all and new_jobs:
                lines = []
                for j in new_jobs:
                    reason = combat_skip_reason(j, blocked_dates, enforce_24h)
                    lines.append(j["msg"] + (" ✅ eligible" if reason is None else f" (skip: {reason})"))
                send_push_chunked(f"🆕 {len(new_jobs)} NEW JOB(S):", lines)

            # Remember what we've seen. Only forget jobs that left the page after a confirmed read.
            current = {j["msg"] for j in jobs}
            if state == "rows" and jobs:
                known_jobs.intersection_update(current)
            known_jobs.update(current)
            save_known_jobs(known_jobs)

            # 2) Fight only for jobs that meet your parameters
            retry = set()
            if AUTO_ACCEPT_ENABLED:
                for j in new_jobs:
                    reason = combat_skip_reason(j, blocked_dates, enforce_24h)
                    if reason:
                        print(f"   ⏭️ not fighting ({reason}): {j['msg']}")
                        continue

                    send_push(f"⚡ COMBAT MODE INITIATED:\n{j['msg']}")
                    result = attempt_auto_accept(page, j["msg"])

                    if result == "WON":
                        send_push(f"🎉 SECURED JOB ({j['duration']}h):\n{j['msg']}")
                        blocked_dates.add(j["date"])
                    elif result == "LOST":
                        send_push(f"⚠️ LOST FIGHT FOR:\n{j['msg']}")
                        if RETRY_LOST_FIGHTS:
                            retry.add(j["msg"])
                    else:
                        send_push(f"🔴 COMBAT CRASHED:\n{j['msg']}\n{result}")

            if retry:
                known_jobs.difference_update(retry)
                save_known_jobs(known_jobs)

            STATE["last_result"] = f"{len(jobs)} jobs on page, {len(new_jobs)} new"
            CONSECUTIVE_ERRORS = 0

        except Exception as global_error:
            print(f"❌ Global Error: {global_error}")
            STATE["last_result"] = "error (see logs)"
            CONSECUTIVE_ERRORS += 1
            if is_browser_crash(global_error):
                CRASH_STREAK += 1
                print(f"   💥 Browser crash #{CRASH_STREAK} in a row")
                if CRASH_STREAK >= 2:
                    kill_leftover_browsers()
                if CRASH_STREAK >= 3:
                    restart_bot("browser keeps crashing")
            else:
                CRASH_STREAK = 0
            if CONSECUTIVE_ERRORS >= 5:
                send_push(f"🔴 Bot has errored {CONSECUTIVE_ERRORS} scans in a row:\n{str(global_error)[:200]}",
                          title="Bot Errors")
                CONSECUTIVE_ERRORS = 0
        finally:
            if context:
                try:
                    context.close()
                except Exception:
                    pass
            if browser:
                try:
                    browser.close()
                except Exception:
                    pass


# ==========================================
# 🧵 BACKGROUND BOT THREAD & SERVER START
# ==========================================
def run_bot_loop():
    known_jobs = load_known_jobs()
    print("🤖 Bot Active. FEATURES: ALL-JOB ALERTS + PERSISTENT COMBAT + DASHBOARD TOGGLES")

    missing = [name for name, value in [
        ("SF_USERNAME", SF_USERNAME), ("SF_PASSWORD", SF_PASSWORD),
        ("PUSHOVER_USER", PUSHOVER_USER), ("PUSHOVER_TOKEN", PUSHOVER_TOKEN),
    ] if not value]
    if missing:
        print(f"⚠️ MISSING ENVIRONMENT VARIABLES: {', '.join(missing)}")
    if not db:
        print("⚠️ Upstash Redis not configured: dashboard changes will reset on restart.")
    if not DASH_PASSWORD:
        print("⚠️ DASH_PASSWORD not set: the dashboard is locked until you set it.")

    send_push("🤖 Bot started")

    while True:
        kill_leftover_browsers()
        reap_zombies()
        try:
            run_check(known_jobs)
        except Exception as e:
            print(f"❌ run_check crashed: {e}")
        time.sleep(CYCLE_SLEEP_SECONDS)


if __name__ == "__main__":
    bot_thread = threading.Thread(target=run_bot_loop, daemon=True)
    bot_thread.start()

    port = int(os.getenv("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)