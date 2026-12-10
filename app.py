import os
import re
import sys
import html
import uuid
import queue
import threading
import logging
import calendar
from collections import deque
from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv
load_dotenv()
from flask import Flask, request, render_template, jsonify, send_file, redirect, url_for
from recall_checker import process_recalls
import resend
import io
import openpyxl
import db
import scheduler
import dealership_locator as dealership_locator_mod
import key_invoice_parser
import xtime_tech_report
import kpi_tracker

# Log everything to stdout
logging.basicConfig(stream=sys.stdout, level=logging.INFO, format='%(asctime)s %(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)


@app.template_filter('format_money')
def _format_money(value):
    """Render a numeric value as '$1,234.56'. Blank/None becomes an em dash."""
    if value is None or value == '':
        return '—'
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return '—'


@app.template_filter('format_short_date')
def _format_short_date(value):
    """Render an ISO date string or date object as MM/DD/YY."""
    if value is None or value == '':
        return ''
    try:
        if isinstance(value, str):
            d = datetime.strptime(value[:10], '%Y-%m-%d').date()
        else:
            d = value
        return d.strftime('%m/%d/%y')
    except (ValueError, TypeError):
        return str(value)


def _key_copy_line(row):
    """One-line, email-ready summary of a key row for the copy-to-clipboard button.

    '316615 - 5YFT4MCE5PP164716 - 23 Toyota Corolla - FB Toyota 9/16'. Blank fields
    keep an em dash placeholder so the segments stay lined up when several rows are
    pasted together. Expects customer_display to already be set on the row.
    """
    dash = '—'

    def val(key):
        v = row.get(key)
        v = '' if v is None else str(v).strip()
        return v or dash

    year = row.get('year')
    yy = str(year)[-2:] if year not in (None, '') else dash
    make = val('make')
    model = val('model')
    customer = (row.get('customer_display') or '').strip() or dash

    # Appt date as M/D, no leading zeros. Built from the parts rather than
    # strftime('%-m/%-d') -- that flag doesn't exist on Windows.
    cut = row.get('cut_date')
    when = dash
    if cut not in (None, ''):
        try:
            d = datetime.strptime(str(cut)[:10], '%Y-%m-%d').date() if isinstance(cut, str) else cut
            when = f"{d.month}/{d.day}"
        except (ValueError, TypeError, AttributeError):
            when = dash

    return f"{val('ro_number')} - {val('vin')} - {yy} {make} {model} - {customer} {when}"


resend.api_key = os.environ.get('RESEND_API_KEY', '')
RESEND_FROM_EMAIL = os.environ.get(
    'RESEND_FROM_EMAIL', 'recallchecks@fredbeans-reporting.com'
)
# The goals reminder comes from its own address on the same verified domain —
# a different domain would need its own DKIM/SPF records in Resend.
KPI_GOALS_FROM_EMAIL = os.environ.get(
    'KPI_GOALS_FROM_EMAIL', f"Mobile-KPITracker@{RESEND_FROM_EMAIL.split('@')[-1]}"
)
KPI_GOALS_REMINDER_TO = [e.strip() for e in os.environ.get(
    'KPI_GOALS_REMINDER_TO', 'chris.gilbert@fredbeans.com,SNawalany@fredbeans.com'
).split(',') if e.strip()]

# In-memory job store and queue
jobs = {}
job_queue = queue.Queue()

# Rolling-window rate limit on /submit. A submission is accepted as long as the
# 6-hour window had room when it arrived — but it's not capped by the limit, so
# a single 400-VIN job goes through and locks the window until enough of its
# VINs age past the 6-hour mark. Scheduled runs are exempt.
RATE_LIMIT_MAX_VINS = 200
RATE_LIMIT_WINDOW = timedelta(hours=6)
_rate_limit_entries = deque()  # (datetime, vin_count)
_rate_limit_lock = threading.Lock()


def _rate_limit_check_and_record(vin_count):
    """If the rolling window has room (current total < max), record this
    submission and return (True, None). Otherwise return (False, message)."""
    now = datetime.now()
    cutoff = now - RATE_LIMIT_WINDOW
    with _rate_limit_lock:
        while _rate_limit_entries and _rate_limit_entries[0][0] < cutoff:
            _rate_limit_entries.popleft()
        current = sum(c for _, c in _rate_limit_entries)
        if current >= RATE_LIMIT_MAX_VINS:
            running = 0
            unblock_at = None
            for ts, c in _rate_limit_entries:
                running += c
                if current - running < RATE_LIMIT_MAX_VINS:
                    unblock_at = ts + RATE_LIMIT_WINDOW
                    break
            # %-I is POSIX-only; fall back for Windows dev where it errors.
            try:
                when = unblock_at.strftime('%-I:%M %p') if unblock_at else 'soon'
            except ValueError:
                when = unblock_at.strftime('%I:%M %p').lstrip('0') if unblock_at else 'soon'
            msg = (
                f"Rate limit reached: {current} VINs submitted in the last "
                f"{int(RATE_LIMIT_WINDOW.total_seconds() // 3600)} hours "
                f"(limit {RATE_LIMIT_MAX_VINS}). Next slot opens at {when}."
            )
            return False, msg
        _rate_limit_entries.append((now, vin_count))
        return True, None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.path.join(BASE_DIR, 'outputs')
os.makedirs(OUTPUT_DIR, exist_ok=True)


def parse_excel_upload(file_storage):
    """Parse uploaded Excel file. Returns (vins, vin_units).
    vin_units is a dict {vin: unit_number} if unit numbers found, else None.
    """
    wb = openpyxl.load_workbook(io.BytesIO(file_storage.read()), read_only=True)
    ws = wb.active

    rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not rows:
        return [], None

    # Auto-detect format: check if col B has VINs
    has_unit = False
    for row in rows:
        if len(row) >= 2 and row[1]:
            val = str(row[1]).strip()
            if len(val) == 17 and val.isalnum():
                has_unit = True
                break

    vins = []
    vin_units = {}

    for row in rows:
        if has_unit:
            if len(row) < 2 or not row[1]:
                continue
            unit = str(row[0]).strip() if row[0] else ''
            vin = str(row[1]).strip().upper()
            if not (len(vin) == 17 and vin.isalnum()):
                continue
            vins.append(vin)
            vin_units[vin] = unit
        else:
            if not row[0]:
                continue
            vin = str(row[0]).strip().upper()
            if not (len(vin) == 17 and vin.isalnum()):
                continue
            vins.append(vin)

    return vins, vin_units if has_unit else None


def queue_worker():
    """Worker thread that processes jobs one at a time from the queue."""
    while True:
        item = job_queue.get()
        job_id, vins, output_file, vin_units = item[:4]
        meta = item[4] if len(item) > 4 else None
        try:
            run_job(job_id, vins, output_file, vin_units, meta=meta)
        except Exception as e:
            logger.error(f"Queue worker error for job {job_id}: {str(e)}")
        finally:
            job_queue.task_done()


# Start the single worker thread
worker_thread = threading.Thread(target=queue_worker, daemon=True)
worker_thread.start()


ALWAYS_CC_EMAIL = 'mobileservice@fredbeans.com'


def enqueue_scheduled_run(schedule_id, triggered_by='scheduled'):
    """Load a schedule, log a run row, and enqueue the job for the worker.

    Called both by APScheduler (cron trigger) and the Run Now button.
    """
    schedule = db.get_schedule(schedule_id)
    if not schedule:
        logger.error(f"enqueue_scheduled_run: schedule {schedule_id} not found")
        return None

    vins = parse_vin_text(schedule.get('vins') or '')
    if not vins:
        logger.error(f"Schedule {schedule_id}: no valid VINs, skipping run")
        run = db.create_run(schedule_id, 0, triggered_by=triggered_by)
        if run:
            db.finish_run(run['id'], recalls_found=0, email_sent=False, error='No valid VINs in schedule')
        return None

    company = schedule['company_name']
    cadence = schedule['cadence']
    recipients = list(schedule.get('recipients') or [])
    subject = f"Automated Recall Check For {company}: {cadence.capitalize()}"

    # Fleet manager call-to-action, built from the account as it stands right
    # now. account_id is nullable (accounts can be deleted out from under a
    # schedule), and a Supabase hiccup must never stop the email going out.
    intro_html = ''
    account_id = schedule.get('account_id')
    if account_id:
        try:
            account = db.get_account(account_id)
            if account:
                intro_html = _fleet_manager_intro_html(account)
        except Exception as e:
            logger.error(f"Schedule {schedule_id}: fleet manager lookup failed: {e}")

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = ''.join(c for c in company if c.isalnum() or c in ' _-').strip().replace(' ', '_')
    filename = f'{safe_name or "Scheduled"}_{cadence}_{timestamp}.xlsx'
    output_file = os.path.join(OUTPUT_DIR, filename)

    run = db.create_run(schedule_id, len(vins), triggered_by=triggered_by)
    run_id = run['id'] if run else None

    job_id = uuid.uuid4().hex[:12]
    has_active = any(j['status'] in ('running', 'starting', 'queued') for j in jobs.values())
    initial_status = 'queued' if has_active else 'starting'

    jobs[job_id] = {
        'status': initial_status,
        'progress': {'current': 0, 'total': len(vins), 'status': initial_status},
        'output_file': output_file,
        'started': datetime.now().isoformat(),
        'vin_count': len(vins),
        'email': None,
        'name': f'{company} ({cadence})',
        'vin_units': None,
        'schedule_id': schedule_id,
        'triggered_by': triggered_by,
    }

    meta = {
        'subject': subject,
        'recipients': recipients,
        'schedule_run_id': run_id,
        'intro_html': intro_html,
    }
    job_queue.put((job_id, vins, output_file, None, meta))
    logger.info(f"Enqueued schedule {schedule_id} ({triggered_by}) as job {job_id}")
    return job_id


# Start APScheduler once the app module is loaded. Single gunicorn worker
# (see gunicorn.conf.py) means exactly one scheduler instance, no dup fires.
try:
    # send_monthly_goals_reminder is defined further down this file, so the
    # lambda defers the lookup to fire time.
    scheduler.start(fire_callback=enqueue_scheduled_run,
                    goals_reminder=lambda: send_monthly_goals_reminder())
except Exception as e:
    logger.error(f"Scheduler failed to start: {e}")


def parse_vin_text(text):
    """Parse a block of text into a list of valid 17-char alphanumeric VINs."""
    return [
        v.upper() for v in (line.strip() for line in text.splitlines() if line.strip())
        if len(v) == 17 and v.isalnum()
    ]


def format_phone(text):
    """Normalize a phone number to xxx-xxx-xxxx. Returns the original string
    unchanged if it doesn't contain a recognizable 10-digit US number."""
    if not text:
        return text
    digits = ''.join(c for c in text if c.isdigit())
    if len(digits) == 11 and digits.startswith('1'):
        digits = digits[1:]
    if len(digits) == 10:
        return f"{digits[0:3]}-{digits[3:6]}-{digits[6:10]}"
    return text


def parse_recipients_text(text):
    """Parse recipients input (newline or comma separated) into a deduped list."""
    if not text:
        return []
    raw = text.replace(',', '\n').splitlines()
    seen = []
    for item in raw:
        e = item.strip()
        if e and e not in seen:
            seen.append(e)
    return seen


def _ensure_always_cc(recipients):
    """Return recipients with ALWAYS_CC_EMAIL appended if not already present."""
    lowered = {r.lower() for r in recipients}
    if ALWAYS_CC_EMAIL.lower() not in lowered:
        return list(recipients) + [ALWAYS_CC_EMAIL]
    return list(recipients)


def _fleet_manager_intro_html(account):
    """Build the 'reach out to the fleet manager' line for a scheduled email.

    Returns '' when the account has no usable contact, so the email renders
    exactly as it did before. Note the sentinels: account_create stores '--'
    in fleet_manager_email when the field is left blank, while the name column
    and both _2 columns store NULL.
    """
    def _clean(value):
        v = (value or '').strip()
        return '' if v in ('--', '-') else v

    def _fragment(name, email, book=False):
        """`book` inserts the 'to book' call to action — only the primary
        contact carries it, so the secondary line doesn't repeat the phrase."""
        name, email = _clean(name), _clean(email)
        who = html.escape(name or email)
        if not who:
            return ''
        out = f"{who} to book" if book else who
        if name and email:
            out += f" (Email: {html.escape(email)})"
        return out

    primary = _fragment(account.get('fleet_manager'), account.get('fleet_manager_email'), book=True)
    secondary = _fragment(account.get('fleet_manager_2'), account.get('fleet_manager_2_email'))

    # No primary on file but a second contact is — promote it rather than
    # emitting a "Secondary" line with nothing above it.
    if not primary:
        primary = _fragment(account.get('fleet_manager_2'), account.get('fleet_manager_2_email'), book=True)
        secondary = ''
    if not primary:
        return ''

    out = f"<p>If there are active recalls with remedies, reach out to Fleet Manager: {primary}</p>"
    if secondary:
        out += f"<p>Secondary Fleet Manager: {secondary}</p>"
    return out


def send_results_email(output_file, result, subject, recipients, intro_html=''):
    """Send the Excel results file to the given recipients via Resend."""
    try:
        filename = os.path.basename(output_file)
        with open(output_file, 'rb') as f:
            file_content = list(f.read())

        with_recalls = result.get('with_recalls', 0)
        processed = result.get('processed', 0)

        to_list = _ensure_always_cc(recipients)

        resend.Emails.send({
            "from": RESEND_FROM_EMAIL,
            "to": to_list,
            "subject": subject,
            "html": (
                f"{intro_html}"
                f"<h2>Ford Recall Check Complete</h2>"
                f"<p>Your recall check has finished processing.</p>"
                f"<ul>"
                f"<li><strong>VINs checked:</strong> {processed}</li>"
                f"<li><strong>Vehicles with recalls:</strong> {with_recalls}</li>"
                f"</ul>"
                f"<p>Your results are attached as an Excel file.</p>"
            ),
            "attachments": [{
                "filename": filename,
                "content": file_content,
            }],
        })
        logger.info(f"Results email sent to {to_list}")
        return True
    except Exception as e:
        logger.error(f"Failed to send email to {recipients}: {str(e)}")
        return False


def run_job(job_id, vins, output_file, vin_units=None, meta=None):
    """Execute a recall check job. `meta` carries optional overrides:
        - subject: str — custom email subject
        - recipients: list[str] — recipient override (replaces the single `email` flow)
        - schedule_run_id: str — row in schedule_runs to finalize when done
    """
    meta = meta or {}

    def on_progress(data):
        jobs[job_id]['progress'] = data

    sent = None
    recalls_found = None
    error_msg = None

    is_scheduled = meta.get('schedule_run_id') is not None

    def _patch_one_time(**fields):
        """Best-effort update of the persisted one_time_runs row. Skipped for
        scheduled jobs (they're tracked in schedule_runs instead)."""
        if is_scheduled:
            return
        try:
            db.update_one_time_run(job_id, **fields)
        except Exception as e:
            logger.error(f"Failed to update one_time_run for job {job_id}: {e}")

    try:
        logger.info(f"Job {job_id}: starting with {len(vins)} VINs")
        jobs[job_id]['status'] = 'running'
        _patch_one_time(status='running')
        result = process_recalls(vins, output_file, progress_callback=on_progress, vin_units=vin_units)
        jobs[job_id]['status'] = 'complete'
        jobs[job_id]['result'] = result
        jobs[job_id]['output_file'] = output_file
        recalls_found = result.get('with_recalls', 0)
        logger.info(f"Job {job_id}: complete - {recalls_found} recalls found")

        if is_scheduled:
            # Scheduled runs always send email (always-CC handles empty recipient lists).
            subject = meta.get('subject') or f"Ford Recall Results - {recalls_found} recall(s) found"
            recipients = meta.get('recipients') or []
            sent = send_results_email(output_file, result, subject, recipients,
                                      intro_html=meta.get('intro_html', ''))
        else:
            email = jobs[job_id].get('email')
            if email:
                subject = f"Ford Recall Results - {recalls_found} recall(s) found"
                sent = send_results_email(output_file, result, subject, [email])
        if sent is not None:
            jobs[job_id]['email_sent'] = sent
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Job {job_id}: FAILED - {error_msg}")
        jobs[job_id]['status'] = 'error'
        jobs[job_id]['error'] = error_msg
    finally:
        run_id = meta.get('schedule_run_id')
        if run_id:
            try:
                db.finish_run(run_id, recalls_found=recalls_found, email_sent=bool(sent), error=error_msg)
            except Exception as e:
                logger.error(f"Failed to finalize schedule_run {run_id}: {e}")
        else:
            final_status = jobs[job_id]['status']
            _patch_one_time(
                status=final_status,
                finished_at=datetime.now(timezone.utc).isoformat(),
                recalls_found=recalls_found,
                email_sent=sent,
                error=error_msg,
            )


@app.route('/test-chrome')
def test_chrome():
    """Test if Chrome can start in this environment"""
    import shutil
    info = {
        'chrome_bin_env': os.environ.get('CHROME_BIN', 'not set'),
        'chromium_exists': os.path.exists('/usr/bin/chromium'),
        'chromedriver_path': shutil.which('chromedriver'),
    }
    try:
        from recall_checker import setup_driver
        logger.info("Testing Chrome startup...")
        driver = setup_driver()
        driver.get('https://www.google.com')
        info['title'] = driver.title
        info['status'] = 'Chrome works!'
        driver.quit()
    except Exception as e:
        info['status'] = f'FAILED: {str(e)}'
        logger.error(f"Chrome test failed: {str(e)}")
    return jsonify(info)


@app.route('/test-supabase')
def test_supabase():
    """Verify Supabase connection and that schedules table is reachable."""
    try:
        return jsonify(db.ping())
    except Exception as e:
        logger.error(f"Supabase ping failed: {str(e)}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/')
def home():
    return render_template('home.html')


@app.route('/used-car-tracker')
def used_car_tracker():
    return render_template('used_car_tracker.html')


@app.route('/dealership-locator', methods=['GET', 'POST'])
def dealership_locator():
    """Rank the 7 Fred Beans Ford stores by driving distance from a user-entered
    address/town/ZIP. Form posts back to this route and renders results inline."""
    if request.method == 'POST':
        search_type = (request.form.get('search_type') or 'zip').strip().lower()
        if search_type not in ('zip', 'city', 'address'):
            search_type = 'zip'
        query = (request.form.get('query') or '').strip()
        if not query:
            return render_template('dealership_locator.html', query='', search_type=search_type,
                                   error='Enter a value to search.')
        if search_type == 'zip' and not (query.isdigit() and len(query) == 5):
            return render_template('dealership_locator.html', query=query, search_type=search_type,
                                   error='ZIP must be 5 digits.')
        result = dealership_locator_mod.find_nearest(query)
        if result.get('error'):
            return render_template('dealership_locator.html', query=query, search_type=search_type,
                                   error=result['error'])
        return render_template('dealership_locator.html', query=query, search_type=search_type,
                               results=result['results'], origin=result['origin'])
    return render_template('dealership_locator.html', query='', search_type='zip')


@app.route('/recall-checker')
def one_time_form():
    active = sum(1 for j in jobs.values() if j['status'] in ('running', 'starting', 'queued'))
    prefill = {}
    account_id = (request.args.get('account_id') or '').strip()
    if account_id:
        try:
            account = db.get_account(account_id)
            if account:
                prefill = {
                    'vins': account.get('vins') or '',
                    'name': account.get('company_name') or '',
                }
        except Exception as e:
            logger.error(f"Failed to prefill one-time form from account {account_id}: {e}")
    return render_template('index.html', active_jobs=active, prefill=prefill)


@app.route('/submit', methods=['POST'])
def submit():
    logger.info("Submit received")

    excel_file = request.files.get('excel_file')
    if excel_file and excel_file.filename:
        vins, vin_units = parse_excel_upload(excel_file)
    else:
        text = request.form.get('vins', '')
        vins = [v.upper() for v in (line.strip() for line in text.splitlines() if line.strip()) if len(v) == 17 and v.isalnum()]
        vin_units = None

    logger.info(f"Parsed {len(vins)} valid VINs")

    if not vins:
        active = sum(1 for j in jobs.values() if j['status'] in ('running', 'starting', 'queued'))
        return render_template('index.html', active_jobs=active, error='No valid VINs found. Each VIN must be exactly 17 alphanumeric characters.')

    allowed, rate_msg = _rate_limit_check_and_record(len(vins))
    if not allowed:
        active = sum(1 for j in jobs.values() if j['status'] in ('running', 'starting', 'queued'))
        logger.warning(f"Submit blocked by rate limit: {rate_msg}")
        return render_template('index.html', active_jobs=active, error=rate_msg)

    email = request.form.get('email', '').strip()
    name = request.form.get('name', '').strip()

    job_id = uuid.uuid4().hex[:12]
    date_str = datetime.now().strftime("%m_%d_%Y")
    safe_name = ''.join(c for c in name if c.isalnum() or c in ' _-').strip().replace(' ', '_')
    if safe_name:
        filename = f'{safe_name}_FordRecalls_{date_str}.xlsx'
    else:
        filename = f'FordRecalls_{date_str}.xlsx'
    output_file = os.path.join(OUTPUT_DIR, filename)

    # Check if another job is already running/queued
    has_active = any(j['status'] in ('running', 'starting', 'queued') for j in jobs.values())
    initial_status = 'queued' if has_active else 'starting'

    jobs[job_id] = {
        'status': initial_status,
        'progress': {'current': 0, 'total': len(vins), 'status': initial_status},
        'output_file': output_file,
        'started': datetime.now().isoformat(),
        'vin_count': len(vins),
        'email': email or None,
        'name': name or None,
        'vin_units': vin_units,
    }

    logger.info(f"Created job {job_id} (status: {initial_status})")

    try:
        db.create_one_time_run(
            job_id=job_id,
            vins=vins,
            status=initial_status,
            customer_name=name or None,
            output_file=output_file,
            email=email or None,
        )
    except Exception as e:
        # Persisting the run is best-effort — if Supabase is down we still
        # want the in-memory job to run. The run just won't appear in the log.
        logger.error(f"Failed to persist one_time_run for job {job_id}: {e}")

    job_queue.put((job_id, vins, output_file, vin_units))

    return redirect(url_for('job_page', job_id=job_id))


@app.route('/job/<job_id>')
def job_page(job_id):
    if job_id not in jobs:
        logger.warning(f"Job page requested for unknown job {job_id}")
        return render_template('status.html', job_id=job_id, job={
            'status': 'error',
            'error': 'Job not found. The server may have restarted. Please go back and try again.',
            'vin_count': 0,
            'progress': {'current': 0, 'total': 0},
        })
    return render_template('status.html', job_id=job_id, job=jobs[job_id])


@app.route('/status/<job_id>')
def status(job_id):
    if job_id not in jobs:
        return jsonify({'status': 'error', 'error': 'Job not found. The server may have restarted. Please go back and try again.', 'progress': {'current': 0, 'total': 0}})
    return jsonify(jobs[job_id])


@app.route('/recall/run-log')
def run_log():
    try:
        rows = db.list_one_time_runs(limit=200)
    except Exception as e:
        logger.error(f"Failed to load one_time_runs: {e}")
        rows = []
    return render_template('dashboard.html', runs=rows)


@app.route('/dashboard')
def dashboard_redirect():
    return redirect(url_for('run_log'))


@app.route('/schedules')
def schedules_list():
    try:
        rows = db.list_schedules()
    except Exception as e:
        logger.error(f"Failed to load schedules: {e}")
        rows = []

    for r in rows:
        r['vin_count'] = len(parse_vin_text(r.get('vins') or ''))
        r['last_run'] = None
        r['last_run_email_sent'] = None
        r['last_run_error'] = None
        r['next_run'] = None
        try:
            recent = db.list_runs(r['id'], limit=1)
            if recent:
                run = recent[0]
                started = run.get('started_at') or ''
                r['last_run'] = started[:16].replace('T', ' ') if started else None
                r['last_run_email_sent'] = run.get('email_sent')
                r['last_run_error'] = run.get('error')
        except Exception as e:
            logger.error(f"Failed to load runs for {r['id']}: {e}")
        try:
            nrt = scheduler.next_run_time(r['id'])
            if nrt is not None:
                # Date-only "MM/DD/YYYY". All scheduled runs fire at 6am ET so
                # the time portion isn't useful day-to-day.
                r['next_run'] = nrt.strftime('%m/%d/%Y')
        except Exception as e:
            logger.error(f"Failed to read next run time for {r['id']}: {e}")

    return render_template(
        'schedules.html',
        schedules=rows,
        locations=db.LOCATIONS,
    )


_SCHEDULE_ANCHOR_OFFSET_DAYS = {'monthly': 30, 'quarterly': 90}


def _compute_anchor_at(cadence):
    """First-fire timestamp for monthly/quarterly schedules: today + 30 or 90
    days, at 6:00 AM Eastern. Daily schedules don't need an anchor (cron handles
    them), so this returns None for anything outside the offset map."""
    offset = _SCHEDULE_ANCHOR_OFFSET_DAYS.get(cadence)
    if offset is None:
        return None
    et = datetime.now(scheduler.TZ)
    first_fire = et.replace(hour=6, minute=0, second=0, microsecond=0) + timedelta(days=offset)
    return first_fire.isoformat()


@app.route('/schedules/new', methods=['GET', 'POST'])
def schedule_new():
    """Account-only creation. Requires ?account_id=X on GET; on POST, the
    account_id field on the form determines the schedule's locked fields
    (company/market/vins are re-derived from the account, ignoring submitted
    values so a tampered form can't drift the schedule from its account)."""
    if request.method == 'POST':
        account_id = (request.form.get('account_id') or '').strip()
        account = db.get_account(account_id) if account_id else None
        if not account:
            return redirect(url_for('accounts_list'))

        form, error = _read_schedule_form(request, locked_account=account)
        if error:
            return render_template(
                'schedule_form.html', schedule=None, form=form, error=error,
                cadences=db.CADENCES, account_locked=account,
            )
        try:
            created = db.create_schedule({
                'company_name': account['company_name'],
                'location': account['market'],
                'cadence': form['cadence'],
                'vins': account.get('vins') or '',
                'recipients': form['recipients'],
                'active': True,
                'account_id': account['id'],
                'anchor_at': _compute_anchor_at(form['cadence']),
            })
            if created:
                scheduler.register(created)
        except Exception as e:
            logger.error(f"Create schedule failed: {e}")
            return render_template(
                'schedule_form.html', schedule=None, form=form, error=str(e),
                cadences=db.CADENCES, account_locked=account,
            )
        return redirect(url_for('schedules_list'))

    # GET: must arrive with ?account_id=...
    account_id = (request.args.get('account_id') or '').strip()
    account = db.get_account(account_id) if account_id else None
    if not account:
        return redirect(url_for('accounts_list'))

    rep_email = db.ACCOUNT_REP_EMAILS.get(account.get('account_rep'))
    form = {
        'company_name': account['company_name'],
        'location': account['market'],
        'vins': account.get('vins') or '',
        'cadence': '',
        'recipients_text': rep_email or '',
        'active': True,
        'account_id': account['id'],
    }
    return render_template(
        'schedule_form.html', schedule=None, form=form,
        cadences=db.CADENCES, account_locked=account,
    )


@app.route('/schedules/<schedule_id>/edit', methods=['GET', 'POST'])
def schedule_edit(schedule_id):
    existing = db.get_schedule(schedule_id)
    if not existing:
        return 'Schedule not found', 404

    # Schedules created post-rebuild always have an account_id. Hydrate the
    # locked fields from the linked account so they always reflect the latest.
    account = db.get_account(existing['account_id']) if existing.get('account_id') else None

    if request.method == 'POST':
        form, error = _read_schedule_form(request, include_active=True, locked_account=account)
        if error:
            form['id'] = schedule_id
            return render_template(
                'schedule_form.html', schedule=existing, form=form, error=error,
                cadences=db.CADENCES, account_locked=account,
            )
        try:
            payload = {
                'cadence': form['cadence'],
                'recipients': form['recipients'],
                'active': form['active'],
            }
            # When the cadence changes, reset the anchor so the new cadence
            # starts a fresh 30/90-day window from "now". Leaving cadence
            # alone keeps the existing anchor (and legacy null-anchor rows
            # remain on cron-on-the-1st).
            if form['cadence'] != existing.get('cadence'):
                payload['anchor_at'] = _compute_anchor_at(form['cadence'])
            if account:
                payload['company_name'] = account['company_name']
                payload['location'] = account['market']
                payload['vins'] = account.get('vins') or ''
            updated = db.update_schedule(schedule_id, payload)
            if updated:
                if updated.get('active'):
                    scheduler.register(updated)
                else:
                    scheduler.unregister(schedule_id)
        except Exception as e:
            logger.error(f"Update schedule failed: {e}")
            return render_template(
                'schedule_form.html', schedule=existing, form=form, error=str(e),
                cadences=db.CADENCES, account_locked=account,
            )
        return redirect(url_for('schedules_list'))

    form = {
        'company_name': (account or existing).get('company_name') or '',
        'location': (account.get('market') if account else existing.get('location')) or '',
        'cadence': existing['cadence'],
        'vins': (account.get('vins') if account else existing.get('vins')) or '',
        'recipients_text': '\n'.join(existing.get('recipients') or []),
        'active': existing.get('active', True),
        'account_id': existing.get('account_id'),
    }
    return render_template(
        'schedule_form.html', schedule=existing, form=form,
        cadences=db.CADENCES, account_locked=account,
    )


@app.route('/schedules/<schedule_id>/delete', methods=['POST'])
def schedule_delete(schedule_id):
    try:
        scheduler.unregister(schedule_id)
        db.delete_schedule(schedule_id)
    except Exception as e:
        logger.error(f"Delete schedule failed: {e}")
    return redirect(url_for('schedules_list'))


@app.route('/schedules/<schedule_id>/run', methods=['POST'])
def schedule_run_now(schedule_id):
    try:
        enqueue_scheduled_run(schedule_id, triggered_by='manual')
    except Exception as e:
        logger.error(f"Run Now failed for {schedule_id}: {e}")
    return redirect(url_for('schedules_list'))


def _read_schedule_form(req, include_active=False, locked_account=None):
    """Validate a schedules form submission. Returns (form_dict, error_or_none).

    When `locked_account` is provided, company/market/VINs are pulled from the
    account record and the corresponding form fields are ignored (visual locks
    only). Cadence and recipients are still required.
    """
    cadence = req.form.get('cadence', '').strip()
    recipients_raw = req.form.get('recipients', '')
    active = bool(req.form.get('active')) if include_active else True
    account_id = req.form.get('account_id', '').strip() or None

    recipients = parse_recipients_text(recipients_raw)

    if locked_account:
        company_name = locked_account['company_name']
        location = locked_account['market']
        vins_raw = locked_account.get('vins') or ''
    else:
        company_name = req.form.get('company_name', '').strip()
        location = req.form.get('location', '').strip()
        vins_raw = req.form.get('vins', '')

    vins = parse_vin_text(vins_raw)

    form = {
        'company_name': company_name,
        'location': location,
        'cadence': cadence,
        'vins': '\n'.join(vins),
        'recipients': recipients,
        'recipients_text': recipients_raw,
        'active': active,
        'account_id': account_id,
    }

    if not company_name:
        return form, 'Company name is required.'
    if location not in db.LOCATIONS:
        return form, 'Please pick a valid location.'
    if cadence not in db.CADENCES:
        return form, 'Please pick a valid cadence.'
    if not vins:
        return form, 'No valid VINs on the linked account. Add VINs to the account before scheduling.'

    return form, None


@app.route('/download/<job_id>')
def download(job_id):
    if job_id not in jobs:
        return 'Job not found', 404
    job = jobs[job_id]
    if job['status'] != 'complete' or not os.path.exists(job.get('output_file', '')):
        return 'File not ready', 400
    return send_file(job['output_file'], as_attachment=True, download_name=os.path.basename(job['output_file']))


# ---------------------------------------------------------------------------
# CRM: Accounts
# ---------------------------------------------------------------------------

def _safe_list_accounts():
    try:
        return db.list_accounts()
    except Exception as e:
        logger.error(f"Failed to list accounts: {e}")
        return []


def _read_account_form(req):
    """Validate the account form. Returns (form_dict, error_or_none)."""
    company_name = req.form.get('company_name', '').strip()
    market = req.form.get('market', '').strip()
    account_rep = req.form.get('account_rep', '').strip()
    fleet_manager = req.form.get('fleet_manager', '').strip()
    fleet_manager_email = req.form.get('fleet_manager_email', '').strip()
    fleet_manager_phone = format_phone(req.form.get('fleet_manager_phone', '').strip())
    fleet_manager_2 = req.form.get('fleet_manager_2', '').strip()
    fleet_manager_2_email = req.form.get('fleet_manager_2_email', '').strip()
    fleet_manager_2_phone = format_phone(req.form.get('fleet_manager_2_phone', '').strip())
    service_type = req.form.get('service_type', '').strip()
    vins_raw = req.form.get('vins', '').strip()
    notes = req.form.get('notes', '').strip()

    vin_list = parse_vin_text(vins_raw)
    vins_normalized = '\n'.join(vin_list)

    form = {
        'company_name': company_name,
        'market': market,
        'account_rep': account_rep,
        'fleet_manager': fleet_manager,
        'fleet_manager_email': fleet_manager_email,
        'fleet_manager_phone': fleet_manager_phone,
        'fleet_manager_2': fleet_manager_2,
        'fleet_manager_2_email': fleet_manager_2_email,
        'fleet_manager_2_phone': fleet_manager_2_phone,
        'service_type': service_type,
        'vins': vins_normalized,
        'vin_count': len(vin_list),
        'notes': notes,
    }

    if not company_name:
        return form, 'Company name is required.'
    if market not in db.MARKETS:
        return form, 'Please pick a valid market.'
    if account_rep not in db.ACCOUNT_REPS:
        return form, 'Please pick a valid account representative.'
    if service_type not in db.SERVICE_TYPES:
        return form, 'Please pick a service type.'
    return form, None


def _account_payload(form):
    return {
        'company_name': form['company_name'],
        'market': form['market'],
        'account_rep': form['account_rep'],
        'fleet_manager': form['fleet_manager'] or None,
        'fleet_manager_email': form['fleet_manager_email'] or '--',
        'fleet_manager_phone': form['fleet_manager_phone'] or '--',
        'fleet_manager_2': form['fleet_manager_2'] or None,
        'fleet_manager_2_email': form['fleet_manager_2_email'] or None,
        'fleet_manager_2_phone': form['fleet_manager_2_phone'] or None,
        'service_type': form['service_type'],
        'vins': form['vins'] or None,
        'notes': form['notes'] or None,
    }


@app.route('/accounts')
def accounts_list():
    try:
        grouped = db.list_accounts_grouped_by_rep()
    except Exception as e:
        logger.error(f"Failed to load accounts: {e}")
        grouped = {rep: [] for rep in db.ACCOUNT_REPS}

    schedules_by_account = {}
    try:
        for s in db.list_schedules():
            aid = s.get('account_id')
            if aid:
                schedules_by_account.setdefault(aid, []).append(s)
    except Exception as e:
        logger.error(f"Failed to load schedules for accounts page: {e}")

    for accounts in grouped.values():
        for acct in accounts:
            acct['vin_count'] = len(parse_vin_text(acct.get('vins') or ''))

    return render_template(
        'accounts.html',
        grouped=grouped,
        reps=db.ACCOUNT_REPS,
        markets=db.MARKETS,
        schedules_by_account=schedules_by_account,
    )


@app.route('/accounts/new', methods=['GET', 'POST'])
def account_new():
    if request.method == 'POST':
        form, error = _read_account_form(request)
        from_lead_id = (request.form.get('from_lead_id') or '').strip() or None
        confirm_duplicate = request.form.get('confirm_duplicate') == '1'
        if error:
            return render_template(
                'account_form.html', account=None, form=form, error=error,
                markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
                from_lead_id=from_lead_id,
            )
        if not confirm_duplicate:
            try:
                duplicates = db.find_duplicate_matches(
                    company_name=form['company_name'],
                    emails=[form.get('fleet_manager_email'), form.get('fleet_manager_2_email')],
                    phones=[form.get('fleet_manager_phone'), form.get('fleet_manager_2_phone')],
                )
            except Exception as e:
                logger.error(f"Duplicate check failed (account create): {e}")
                duplicates = []
            # When converting a lead, the source lead itself isn't a duplicate.
            if from_lead_id:
                duplicates = [d for d in duplicates if not (d['table'] == 'leads' and d['id'] == from_lead_id)]
            if duplicates:
                return render_template(
                    'account_form.html', account=None, form=form, error=None,
                    markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
                        from_lead_id=from_lead_id, duplicates=duplicates,
                )
        try:
            if from_lead_id:
                created = db.convert_lead_to_account(from_lead_id, _account_payload(form))
            else:
                created = db.create_account(_account_payload(form))
            if not created:
                raise RuntimeError('Account create returned no row')
        except Exception as e:
            logger.error(f"Create account failed: {e}")
            return render_template(
                'account_form.html', account=None, form=form, error=str(e),
                markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
                from_lead_id=from_lead_id,
            )
        return redirect(url_for('accounts_list'))

    return render_template(
        'account_form.html', account=None, form={},
        markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
        from_lead_id=None,
    )


@app.route('/accounts/<account_id>/edit', methods=['GET', 'POST'])
def account_edit(account_id):
    try:
        existing = db.get_account(account_id)
    except Exception as e:
        logger.error(f"Failed to load account {account_id}: {e}")
        existing = None
    if not existing:
        return 'Account not found', 404

    if request.method == 'POST':
        form, error = _read_account_form(request)
        if error:
            return render_template(
                'account_form.html', account=existing, form=form, error=error,
                markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
                from_lead_id=None,
            )
        try:
            payload = _account_payload(form)
            db.update_account(account_id, payload)
            # Keep linked schedules' VIN list in sync. Account is the source
            # of truth; schedules just snapshot it on save so the next run
            # picks up the new fleet.
            new_vins = payload.get('vins') or ''
            if (existing.get('vins') or '') != new_vins:
                for s in db.list_schedules_for_account(account_id):
                    try:
                        db.update_schedule(s['id'], {'vins': new_vins})
                    except Exception as sync_err:
                        logger.error(f"Failed to sync VINs to schedule {s['id']}: {sync_err}")
        except Exception as e:
            logger.error(f"Update account failed: {e}")
            return render_template(
                'account_form.html', account=existing, form=form, error=str(e),
                markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
                from_lead_id=None,
            )
        return redirect(url_for('accounts_list'))

    form = {
        'company_name': existing.get('company_name') or '',
        'market': existing.get('market') or '',
        'account_rep': existing.get('account_rep') or '',
        'fleet_manager': existing.get('fleet_manager') or '',
        'fleet_manager_email': (existing.get('fleet_manager_email') or '').replace('--', ''),
        'fleet_manager_phone': (existing.get('fleet_manager_phone') or '').replace('--', ''),
        'fleet_manager_2': existing.get('fleet_manager_2') or '',
        'fleet_manager_2_email': existing.get('fleet_manager_2_email') or '',
        'fleet_manager_2_phone': existing.get('fleet_manager_2_phone') or '',
        'service_type': existing.get('service_type') or '',
        'vins': existing.get('vins') or '',
        'vin_count': len(parse_vin_text(existing.get('vins') or '')),
        'notes': existing.get('notes') or '',
    }
    return render_template(
        'account_form.html', account=existing, form=form,
        markets=db.MARKETS, reps=db.ACCOUNT_REPS, service_types=db.SERVICE_TYPES,
        from_lead_id=None,
    )


@app.route('/accounts/<account_id>/delete', methods=['POST'])
def account_delete(account_id):
    try:
        # Cascade-delete linked schedules so they don't become orphaned (they
        # have no edit path once their account is gone, since schedules are
        # only created from accounts).
        for s in db.list_schedules_for_account(account_id):
            try:
                scheduler.unregister(s['id'])
            except Exception as sched_err:
                logger.error(f"Failed to unregister schedule {s['id']}: {sched_err}")
            try:
                db.delete_schedule(s['id'])
            except Exception as del_err:
                logger.error(f"Failed to delete schedule {s['id']}: {del_err}")
        db.delete_account(account_id)
    except Exception as e:
        logger.error(f"Delete account failed: {e}")
    return redirect(url_for('accounts_list'))


# ---------------------------------------------------------------------------
# Mobile Keys (Key Database)
# ---------------------------------------------------------------------------

def _key_year_range():
    """Years for the form dropdown. Extends to next year each January."""
    current = datetime.now().year
    upper = max(2026, current + 1)
    return list(range(upper, 1999, -1))  # descending, newest first


def _parse_money(raw):
    """Parse a money-ish form value. Returns (float_or_None, error).

    Accepts blank (None), bare numbers, and '$1,234.56'-style strings. The
    Excel uses '--' for missing parts costs — treat that the same as blank.
    """
    if raw is None:
        return None, None
    s = str(raw).strip()
    if s == '' or s == '--' or s == '-':
        return None, None
    cleaned = s.replace('$', '').replace(',', '').strip()
    try:
        return float(cleaned), None
    except ValueError:
        return None, f"Invalid money value: {raw!r}"


def _compute_key_totals(row):
    """Attach derived totals to a mobile_keys row dict for display."""
    fob = float(row.get('key_fob_cost') or 0)
    blank = float(row.get('key_blank_cost') or 0)
    programming = float(row.get('programming_cost') or 0)
    parts_total = fob + blank
    # Billed Total = parts + parts markup + programming. Markup depends on who's
    # billed: Internal 10%, Customer 35%.
    markup_rate = (db.KEY_MARKUP_CUSTOMER if row.get('end_user') == 'Customer'
                   else db.KEY_MARKUP_INTERNAL)
    row['total_parts_cost'] = parts_total
    row['total_cost'] = parts_total * (1 + markup_rate) + programming
    # Internal keys may carry a person (car already sold, key cut at their
    # house). Shown as "FB Chevrolet - Mark Macy"; blank falls back to the store.
    contact = (row.get('internal_contact') or '').strip()
    name = row.get('customer_name') or ''
    row['customer_display'] = f"{name} - {contact}" if contact else name
    # Pre-rendered line for the Key Database "Copy Tool" button.
    row['copy_line'] = _key_copy_line(row)
    return row


def _parse_mobile_key_form(req):
    """Read + validate the mobile-key form. Returns (form, error, payload).

    `form` always holds the raw inputs so the template can re-render on
    validation failure without losing what the rep typed. On success
    `error` is None and `payload` is the dict ready for the DB; on failure
    `error` is the message and `payload` is None.
    """
    form = {
        'cut_date': (req.form.get('cut_date') or '').strip(),
        'end_user': (req.form.get('end_user') or '').strip(),
        'source': (req.form.get('source') or '').strip(),
        'customer_name_internal': (req.form.get('customer_name_internal') or '').strip(),
        'customer_name_external': (req.form.get('customer_name_external') or '').strip(),
        'internal_contact': (req.form.get('internal_contact') or '').strip(),
        'ro_number': (req.form.get('ro_number') or '').strip(),
        'vin': (req.form.get('vin') or '').strip().upper(),
        'year': (req.form.get('year') or '').strip(),
        'make': (req.form.get('make') or '').strip(),
        'model': (req.form.get('model') or '').strip(),
        'mileage': (req.form.get('mileage') or '').strip(),
        'key_type': (req.form.get('key_type') or '').strip(),
        'key_fob_part_number': (req.form.get('key_fob_part_number') or '').strip(),
        'key_fob_cost': (req.form.get('key_fob_cost') or '').strip(),
        'key_blank_part_number': (req.form.get('key_blank_part_number') or '').strip(),
        'key_blank_cost': (req.form.get('key_blank_cost') or '').strip(),
        'programming_cost': (req.form.get('programming_cost') or '').strip(),
        'offset_eligible': req.form.get('offset_eligible', 'Y'),
        'notes': (req.form.get('notes') or '').strip(),
    }

    # Appt Date is optional — reps may log a key before it's scheduled.
    if form['cut_date']:
        try:
            cut_date = datetime.strptime(form['cut_date'], '%Y-%m-%d').date()
        except ValueError:
            return form, 'Appt Date must be a valid date.', None
    else:
        cut_date = None

    if form['end_user'] not in db.KEY_END_USERS:
        return form, 'Pay Type must be Internal or Customer.', None

    if form['source'] not in db.KEY_SOURCES:
        return form, 'Pick a Source from the list.', None

    if form['end_user'] == 'Internal':
        customer_name = form['customer_name_internal']
        if customer_name not in db.KEY_INTERNAL_CUSTOMERS:
            return form, 'Pick an internal customer from the list.', None
        # Optional free text — the person we're meeting when the car was sold.
        internal_contact = form['internal_contact']
    else:
        customer_name = form['customer_name_external']
        if not customer_name:
            return form, 'Customer Name is required.', None
        # Internal-only field; drop any stale value when billing flips.
        internal_contact = ''

    if len(form['vin']) != 17 or not form['vin'].isalnum():
        return form, 'VIN must be exactly 17 alphanumeric characters.', None

    try:
        year = int(form['year'])
    except (TypeError, ValueError):
        return form, 'Year is required.', None
    if year < 2000 or year > 2100:
        return form, 'Year is out of range.', None

    if form['make'] not in db.KEY_MAKES:
        return form, 'Pick a Make from the list.', None
    if not form['model']:
        return form, 'Model is required.', None
    if form['key_type'] not in db.KEY_TYPES:
        return form, 'Pick a Key Type from the list.', None

    # Optional — blank (or "--") saves as NULL and shows as "--" on the list.
    mileage_raw = form['mileage'].replace(',', '').strip()
    if mileage_raw in ('', '--', '-'):
        mileage = None
    elif mileage_raw.isdecimal() and int(mileage_raw) <= 2_000_000:
        mileage = int(mileage_raw)
    else:
        return form, 'Mileage must be a whole number, e.g. 32150.', None

    fob_cost, err = _parse_money(form['key_fob_cost'])
    if err:
        return form, err, None
    blank_cost, err = _parse_money(form['key_blank_cost'])
    if err:
        return form, err, None
    programming_cost, err = _parse_money(form['programming_cost'])
    if err:
        return form, err, None
    if programming_cost is None:
        programming_cost = db.KEY_PROGRAMMING_COST_DEFAULT

    fob_part = form['key_fob_part_number']
    if fob_part in ('--', '-'):
        fob_part = ''
    blank_part = form['key_blank_part_number']
    if blank_part in ('--', '-'):
        blank_part = ''
    ro_number = form['ro_number']
    if ro_number in ('--', '-'):
        ro_number = ''

    payload = {
        'cut_date': cut_date.isoformat() if cut_date else None,
        'end_user': form['end_user'],
        'source': form['source'],
        'customer_name': customer_name,
        'internal_contact': internal_contact or None,
        'ro_number': ro_number or None,
        'vin': form['vin'],
        'year': year,
        'make': form['make'],
        'model': form['model'],
        'mileage': mileage,
        'key_type': form['key_type'],
        'key_fob_part_number': fob_part or None,
        'key_fob_cost': fob_cost,
        'key_blank_part_number': blank_part or None,
        'key_blank_cost': blank_cost,
        'programming_cost': programming_cost,
        'offset_eligible': form['offset_eligible'] == 'Y',
        'notes': form['notes'] or None,
    }
    return form, None, payload


def _mobile_key_form_context(form=None, key=None, error=None):
    return dict(
        form=form or {},
        key=key,
        error=error,
        years=_key_year_range(),
        internal_customers=db.KEY_INTERNAL_CUSTOMERS,
        makes=db.KEY_MAKES,
        key_types=db.KEY_TYPES,
        end_users=db.KEY_END_USERS,
        sources=db.KEY_SOURCES,
        programming_default=db.KEY_PROGRAMMING_COST_DEFAULT,
    )


@app.route('/mobile-keys')
def mobile_keys_list():
    try:
        rows = db.list_mobile_keys()
    except Exception as e:
        logger.error(f"Failed to list mobile keys: {e}")
        rows = []
    try:
        forms = db.ownership_form_dates()
    except Exception as e:
        logger.error(f"Failed to list ownership forms: {e}")
        forms = {}
    for r in rows:
        _compute_key_totals(r)
        fd = forms.get(r.get('id'))
        r['form_date'] = f"{fd[5:7]}/{fd[8:10]}/{fd[:4]}" if fd else ''
    # Skipped keys (never ordered, we knew we couldn't do them) get their own
    # table under the main one.
    return render_template('mobile_keys.html',
                           keys=[r for r in rows if not r.get('skipped')],
                           skipped_keys=[r for r in rows if r.get('skipped')])


def _key_analytics(rows):
    """Per-make breakdown + revenue for one period of keys.

    Avg Cost is the mean billed Total (total_cost from _compute_key_totals);
    Rev is the sum of those; Offset is $170 per offset-eligible key.

    Keys marked Unable (we had the key, tried everything, it didn't work) are
    left out of every figure above and listed on their own, with the parts
    cost we ate on them. Sublet keys (another dealership did the programming)
    still got done, so they count everywhere; they're just called out.
    """
    # Skipped keys were never attempted -- they don't belong in any figure,
    # just listed in their own section at the bottom.
    skipped = sorted((r for r in rows if r.get('skipped')),
                     key=lambda r: str(r.get('cut_date') or ''), reverse=True)
    rows = [r for r in rows if not r.get('skipped')]
    unable = [r for r in rows if r.get('unable')]
    rows = [r for r in rows if not r.get('unable')]
    unable.sort(key=lambda r: str(r.get('cut_date') or ''), reverse=True)
    by_make = {}
    for r in rows:
        make = r.get('make') or 'Unknown'
        by_make.setdefault(make, []).append(r['total_cost'])
    makes = [{'make': m, 'count': len(c), 'avg_cost': sum(c) / len(c)}
             for m, c in by_make.items()]
    makes.sort(key=lambda m: (-m['count'], m['make']))

    # Keys by customer: Internal keys by store; every Customer-pay key rolls
    # up into one "Customer Pay" line.
    by_customer = {}
    for r in rows:
        if r.get('end_user') == 'Internal':
            name = r.get('customer_name') or 'Unknown'
        else:
            name = 'Customer Pay'
        by_customer.setdefault(name, []).append(r['total_cost'])
    customers = [{'customer': n, 'count': len(c), 'avg_cost': sum(c) / len(c)}
                 for n, c in by_customer.items()]
    customers.sort(key=lambda c: (-c['count'], c['customer']))
    revenue = sum(r['total_cost'] for r in rows)
    offset_keys = sum(1 for r in rows if r.get('offset_eligible'))
    return {
        'makes': makes,
        'customers': customers,
        'total_keys': len(rows),
        'avg_cost': revenue / len(rows) if rows else 0,
        'revenue': revenue,
        'offset': offset_keys * db.KEY_OFFSET_VALUE,
        'unable': unable,
        'skipped': skipped,
        'unable_cost': sum(r['total_parts_cost'] for r in unable),
        'sublet': sorted((r for r in rows if r.get('sublet')),
                         key=lambda r: str(r.get('cut_date') or ''), reverse=True),
    }


@app.route('/mobile-keys/analytics')
def mobile_key_analytics():
    """Key Analytics: one month (by cut date, default this month) or Overall."""
    try:
        rows = db.list_mobile_keys()
    except Exception as e:
        logger.error(f"Failed to load keys for analytics: {e}")
        rows = []
    for r in rows:
        _compute_key_totals(r)

    # Every month that has a key cut in it, newest first. Undated keys only
    # count towards Overall.
    # The current month is always offered (and is the default) even before a
    # key has been cut in it.
    current = datetime.now(scheduler.TZ).strftime('%Y-%m')
    months = sorted({str(r['cut_date'])[:7] for r in rows if r.get('cut_date')} | {current},
                    reverse=True)
    periods = [{'value': 'overall', 'label': 'Overall'}] + [
        {'value': m, 'label': _month_label(m + '-01')} for m in months
    ]
    period = request.args.get('period', current)
    if period not in months:
        period = 'overall'
    else:
        rows = [r for r in rows if str(r.get('cut_date') or '')[:7] == period]

    label = next(p['label'] for p in periods if p['value'] == period)
    return render_template('mobile_key_analytics.html', periods=periods,
                           period=period, period_label=label,
                           stats=_key_analytics(rows))


@app.route('/mobile-keys/new', methods=['GET', 'POST'])
def mobile_key_new():
    if request.method == 'POST':
        form, error, payload = _parse_mobile_key_form(request)
        if error:
            return render_template(
                'mobile_key_form.html',
                **_mobile_key_form_context(form=form, error=error),
            )
        try:
            db.create_mobile_key(payload)
        except Exception as e:
            logger.error(f"Create mobile key failed: {e}")
            return render_template(
                'mobile_key_form.html',
                **_mobile_key_form_context(form=form, error=str(e)),
            )
        return redirect(url_for('mobile_keys_list'))

    # GET: prefill with sensible defaults
    today = datetime.now().date().isoformat()
    form = {
        'cut_date': today,
        'end_user': 'Internal',
        'source': db.KEY_SOURCE_DEFAULT,
        'programming_cost': f"{db.KEY_PROGRAMMING_COST_DEFAULT:.2f}",
        'offset_eligible': 'Y',
    }
    return render_template(
        'mobile_key_form.html',
        **_mobile_key_form_context(form=form),
    )


@app.route('/mobile-keys/<key_id>/edit', methods=['GET', 'POST'])
def mobile_key_edit(key_id):
    try:
        existing = db.get_mobile_key(key_id)
    except Exception as e:
        logger.error(f"Failed to load mobile key {key_id}: {e}")
        existing = None
    if not existing:
        return 'Key record not found', 404

    if request.method == 'POST':
        form, error, payload = _parse_mobile_key_form(request)
        if error:
            return render_template(
                'mobile_key_form.html',
                **_mobile_key_form_context(form=form, key=existing, error=error),
            )
        try:
            db.update_mobile_key(key_id, payload)
        except Exception as e:
            logger.error(f"Update mobile key failed: {e}")
            return render_template(
                'mobile_key_form.html',
                **_mobile_key_form_context(form=form, key=existing, error=str(e)),
            )
        return redirect(url_for('mobile_keys_list'))

    is_internal = existing.get('end_user') == 'Internal'
    form = {
        'cut_date': existing.get('cut_date') or '',
        'end_user': existing.get('end_user') or 'Internal',
        'source': existing.get('source') or db.KEY_SOURCE_DEFAULT,
        'customer_name_internal': existing.get('customer_name') if is_internal else '',
        'customer_name_external': existing.get('customer_name') if not is_internal else '',
        'internal_contact': existing.get('internal_contact') or '',
        'ro_number': existing.get('ro_number') or '',
        'vin': existing.get('vin') or '',
        'year': str(existing.get('year') or ''),
        'make': db.normalize_key_make(existing.get('make')) or '',
        'model': existing.get('model') or '',
        'mileage': str(existing['mileage']) if existing.get('mileage') is not None else '',
        'key_type': existing.get('key_type') or '',
        'key_fob_part_number': existing.get('key_fob_part_number') or '',
        'key_fob_cost': f"{float(existing['key_fob_cost']):.2f}" if existing.get('key_fob_cost') is not None else '',
        'key_blank_part_number': existing.get('key_blank_part_number') or '',
        'key_blank_cost': f"{float(existing['key_blank_cost']):.2f}" if existing.get('key_blank_cost') is not None else '',
        'programming_cost': f"{float(existing.get('programming_cost') or db.KEY_PROGRAMMING_COST_DEFAULT):.2f}",
        'offset_eligible': 'Y' if existing.get('offset_eligible') else 'N',
        'notes': existing.get('notes') or '',
    }
    return render_template(
        'mobile_key_form.html',
        **_mobile_key_form_context(form=form, key=existing),
    )


@app.route('/mobile-keys/<key_id>/delete', methods=['POST'])
def mobile_key_delete(key_id):
    try:
        db.delete_mobile_key(key_id)
    except Exception as e:
        logger.error(f"Delete mobile key failed: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/toggle-status', methods=['POST'])
def mobile_key_toggle_status(key_id):
    status_done = request.form.get('status_done') == '1'
    try:
        db.set_mobile_key_status(key_id, status_done)
    except Exception as e:
        logger.error(f"Toggle status failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/toggle-ordered', methods=['POST'])
def mobile_key_toggle_ordered(key_id):
    ordered = request.form.get('ordered') == '1'
    try:
        db.set_mobile_key_ordered(key_id, ordered)
    except Exception as e:
        logger.error(f"Toggle ordered failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/toggle-closed', methods=['POST'])
def mobile_key_toggle_closed(key_id):
    ro_closed = request.form.get('ro_closed') == '1'
    try:
        db.set_mobile_key_closed(key_id, ro_closed)
    except Exception as e:
        logger.error(f"Toggle closed failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/toggle-unable', methods=['POST'])
def mobile_key_toggle_unable(key_id):
    try:
        db.set_mobile_key_outcome(key_id, 'unable', request.form.get('unable') == '1')
    except Exception as e:
        logger.error(f"Toggle unable failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/toggle-skipped', methods=['POST'])
def mobile_key_toggle_skipped(key_id):
    try:
        db.set_mobile_key_outcome(key_id, 'skipped', request.form.get('skipped') == '1')
    except Exception as e:
        logger.error(f"Toggle skipped failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/toggle-sublet', methods=['POST'])
def mobile_key_toggle_sublet(key_id):
    try:
        db.set_mobile_key_outcome(key_id, 'sublet', request.form.get('sublet') == '1')
    except Exception as e:
        logger.error(f"Toggle sublet failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/key-code', methods=['POST'])
def mobile_key_set_key_code(key_id):
    # Driven by the Key Code modal: "Save" submits key_code=1 with the entered
    # text; "Uncheck" submits key_code=0 and the code is cleared.
    checked = request.form.get('key_code') == '1'
    code_value = (request.form.get('key_code_value') or '').strip() or None
    if not checked:
        code_value = None
    try:
        db.set_mobile_key_key_code(key_id, checked, code_value)
    except Exception as e:
        logger.error(f"Set key code failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/<key_id>/ownership-form')
def mobile_key_ownership_form(key_id):
    # The "Form" button in the Key Code modal: Ford's Vehicle Ownership
    # Verification Form, filled in for this key, opened inline in a new tab.
    # The first click generates it and saves it against the key; every later
    # click serves that saved copy, so the attachment keeps its original date.
    # ?d= is the browser's local date at the click (the form's date); the
    # server date is only a fallback.
    import ownership_form
    from datetime import date
    saved = None
    try:
        saved = db.get_ownership_form(key_id)
    except Exception as e:
        logger.error(f"Load ownership form failed for {key_id}: {e}")
    if saved:
        return send_file(io.BytesIO(saved['pdf']), mimetype='application/pdf',
                         as_attachment=False, download_name=saved['filename'])

    key = db.get_mobile_key(key_id)
    if not key:
        return 'Key not found', 404
    try:
        on = date.fromisoformat(request.args.get('d', ''))
    except ValueError:
        on = date.today()
    pdf = ownership_form.build_form(key.get('year'), key.get('make'), key.get('model'), key.get('vin'), on)
    name = f"Ownership Form - {(key.get('vin') or key_id)}.pdf"
    try:
        db.save_ownership_form(key_id, on, name, pdf)
    except Exception as e:
        # Still hand the form over; it just won't be kept.
        logger.error(f"Save ownership form failed for {key_id}: {e}")
    return send_file(io.BytesIO(pdf), mimetype='application/pdf', as_attachment=False, download_name=name)


@app.route('/mobile-keys/<key_id>/notes', methods=['POST'])
def mobile_key_set_notes(key_id):
    # Driven by the Notes column modal on the list pages. Empty text clears it.
    notes = (request.form.get('notes') or '').strip() or None
    try:
        db.set_mobile_key_notes(key_id, notes)
    except Exception as e:
        logger.error(f"Set notes failed for {key_id}: {e}")
    return redirect(url_for('mobile_keys_list'))


@app.route('/mobile-keys/api/reorder', methods=['POST'])
def mobile_key_reorder():
    payload = request.get_json(silent=True) or {}
    ids = payload.get('ids')
    if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
        return jsonify({'ok': False, 'error': 'ids must be a list of strings'}), 400
    try:
        db.reorder_mobile_keys(ids)
    except Exception as e:
        logger.error(f"Reorder mobile keys failed: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500
    return jsonify({'ok': True})


@app.route('/mobile-keys/notepad')
def mobile_key_notepad():
    try:
        notepad = db.get_key_notepad()
    except Exception as e:
        logger.error(f"Failed to load key notepad: {e}")
        notepad = None
    return render_template('mobile_key_notepad.html', notepad=notepad or {})


@app.route('/mobile-keys/notepad/api/save', methods=['POST'])
def mobile_key_notepad_api_save():
    payload = request.get_json(silent=True) or {}
    body = payload.get('body')
    if not isinstance(body, str):
        return jsonify({'ok': False, 'error': 'body must be a string'}), 400
    try:
        row = db.save_key_notepad(body)
    except Exception as e:
        logger.error(f"Key notepad save failed: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500
    return jsonify({'ok': True, 'updated_at': (row or {}).get('updated_at')})


@app.route('/mobile-keys/contacts')
def mobile_key_contacts():
    try:
        contacts = db.list_key_code_contacts()
    except Exception as e:
        logger.error(f"Failed to list key code contacts: {e}")
        contacts = []
    return render_template('mobile_key_contacts.html', contacts=contacts)


def _clean_key_code_contact_payload(payload):
    """Pull store/name/email/notes out of a JSON payload, blanks -> None."""
    out = {}
    for field in ('store', 'name', 'email', 'notes'):
        if field in payload:
            out[field] = (payload.get(field) or '').strip() or None
    return out


@app.route('/mobile-keys/contacts/api/create', methods=['POST'])
def mobile_key_contacts_api_create():
    try:
        payload = request.get_json(silent=True) or {}
        data = _clean_key_code_contact_payload(payload)
        if not any(data.values()):
            return jsonify({'ok': False, 'error': 'empty contact'}), 400
        row = db.create_key_code_contact(data)
        return jsonify({'ok': True, 'row': row})
    except Exception as e:
        logger.error(f"key code contact create failed: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/mobile-keys/contacts/api/update/<contact_id>', methods=['POST'])
def mobile_key_contacts_api_update(contact_id):
    try:
        payload = request.get_json(silent=True) or {}
        data = _clean_key_code_contact_payload(payload)
        if not data:
            return jsonify({'ok': False, 'error': 'no fields to update'}), 400
        row = db.update_key_code_contact(contact_id, data)
        return jsonify({'ok': True, 'row': row})
    except Exception as e:
        logger.error(f"key code contact update failed: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/mobile-keys/contacts/api/delete/<contact_id>', methods=['POST'])
def mobile_key_contacts_api_delete(contact_id):
    try:
        db.delete_key_code_contact(contact_id)
        return jsonify({'ok': True})
    except Exception as e:
        logger.error(f"key code contact delete failed: {e}")
        return jsonify({'ok': False, 'error': str(e)}), 500


# ---------------------------------------------------------------------------
# Mobile Keys — parts invoice import
# ---------------------------------------------------------------------------

MAX_INVOICE_BYTES = 10 * 1024 * 1024

# The four columns an invoice can fill in.
INVOICE_FIELDS = (
    ('fob_pn', 'key_fob_part_number'),
    ('fob_cost', 'key_fob_cost'),
    ('blank_pn', 'key_blank_part_number'),
    ('blank_cost', 'key_blank_cost'),
)


def _read_invoice_upload(req):
    """Pull the invoice PDF off the request as bytes. Returns (data, error).

    Mirrors parse_excel_upload: the file is read fully into memory and never
    touches disk. Size is checked here rather than via MAX_CONTENT_LENGTH,
    which would also constrain the Excel upload on /submit.
    """
    upload = req.files.get('invoice')
    if not upload or not upload.filename:
        return None, 'Pick an invoice PDF to upload.'
    if not upload.filename.lower().endswith('.pdf'):
        return None, 'That file isn\'t a PDF. Save the invoice as a PDF and try again.'
    data = upload.read()
    if not data:
        return None, 'That file was empty.'
    if len(data) > MAX_INVOICE_BYTES:
        return None, 'That PDF is larger than 10 MB.'
    if not data.startswith(b'%PDF'):
        return None, 'That file has a .pdf name but isn\'t a PDF.'
    return data, None


def _invoice_match_keys(row):
    """(vin, ro) for a mobile_keys row, normalised for comparison."""
    return (
        (row.get('vin') or '').strip().upper(),
        re.sub(r'\D', '', row.get('ro_number') or ''),
    )


def _match_invoice_groups(groups, keys):
    """Attach a mobile_keys row to each parsed invoice group.

    Returns (matched, conflicts, unmatched). Matching runs in tiers across all
    groups — every exact VIN+RO hit claims its row before any looser tier gets
    a look — and a row can only be claimed once:

      1. VIN and RO both match          (clean)
      2. VIN matches, RO differs        (the invoice's RO was typed wrong)
      3. RO matches, VIN differs/blank

    VIN wins over RO because that's what's been true in practice: a parts clerk
    put two Rav-4 keys on the Tacoma's RO, and the dashboard was the correct one.
    """
    by_vin_ro, by_vin, by_ro = {}, {}, {}
    for row in keys:
        vin, ro = _invoice_match_keys(row)
        if vin and ro:
            by_vin_ro.setdefault((vin, ro), []).append(row)
        if vin:
            by_vin.setdefault(vin, []).append(row)
        if ro:
            by_ro.setdefault(ro, []).append(row)

    proposals = []
    for index, group in enumerate(groups):
        proposals.append({
            'token': str(index),
            'group': group,
            'vin': group['vin'],
            'ro_number': group['ro_number'],
            'key': None,
            'match_note': None,
            'reason': None,
        })

    claimed = set()

    def candidates(bucket, lookup):
        return [r for r in bucket.get(lookup, []) if r['id'] not in claimed]

    def resolve(tier):
        for p in proposals:
            if p['key'] is not None or p['group']['too_many_parts']:
                continue
            vin, ro = p['vin'], re.sub(r'\D', '', p['ro_number'] or '')
            if tier == 1:
                found = candidates(by_vin_ro, (vin, ro))
                note = None
            elif tier == 2:
                found = candidates(by_vin, vin)
                note = None
            else:
                found = candidates(by_ro, ro)
                note = None

            if len(found) == 1:
                row = found[0]
                row_vin, row_ro = _invoice_match_keys(row)
                if tier == 2:
                    note = (f"Invoice says RO {p['ro_number']}, this key is RO "
                            f"{row.get('ro_number') or '(none)'} — matched on VIN.")
                elif tier == 3:
                    note = (f"VIN on the invoice ({vin}) doesn't match this key's VIN "
                            f"({row_vin or '(none)'}) — matched on RO.")
                p['key'] = row
                p['match_note'] = note
                claimed.add(row['id'])
            elif len(found) > 1:
                p['reason'] = (f"{len(found)} keys share that "
                               f"{'VIN' if tier == 2 else 'RO'} — pick one by hand.")

    for tier in (1, 2, 3):
        resolve(tier)

    matched, conflicts, unmatched = [], [], []
    for p in proposals:
        group = p['group']
        if group['too_many_parts']:
            p['reason'] = (f"{len(group['items'])} parts billed against this RO/VIN — "
                           f"too many to split into a fob and a blank.")
            unmatched.append(p)
            continue
        if p['key'] is None:
            p['reason'] = p['reason'] or 'No key in the database with that VIN or RO.'
            unmatched.append(p)
            continue

        row = p['key']
        p['key_id'] = row['id']
        p['existing'] = {col: row.get(col) for _, col in INVOICE_FIELDS}
        p['proposed'] = {col: group.get(col) for _, col in INVOICE_FIELDS}

        before = _compute_key_totals(dict(row))
        after = dict(row)
        for _, col in INVOICE_FIELDS:
            if group.get(col) is not None:
                after[col] = group[col]
        p['before'] = before
        p['after'] = _compute_key_totals(after)

        if any(v not in (None, '') for v in p['existing'].values()):
            conflicts.append(p)
        else:
            matched.append(p)

    return matched, conflicts, unmatched


def _import_error(message, status=400):
    return jsonify({'error': message}), status


@app.route('/mobile-keys/import', methods=['GET', 'POST'])
def mobile_key_import():
    # Import Invoice lives in a popup on the Key Database now. A GET (old
    # bookmark) lands there with the popup open; the popup POSTs here with
    # fetch and drops the returned review fragment into itself.
    if request.method == 'GET':
        return redirect(url_for('mobile_keys_list', **{'import': 1}))

    data, error = _read_invoice_upload(request)
    if error:
        return _import_error(error)

    try:
        parsed = key_invoice_parser.parse_invoice_pdf(data)
    except ValueError as e:
        return _import_error(str(e))
    except Exception as e:
        logger.error(f"Invoice parse failed: {e}")
        return _import_error('Could not read that invoice. It may be an unusual layout.')

    if not parsed['groups']:
        return _import_error('No parts found on that invoice — it may be a scan with no text layer.')

    try:
        keys = db.list_mobile_keys()
    except Exception as e:
        logger.error(f"Failed to load keys for invoice match: {e}")
        return _import_error('Could not load the Key Database to match against. Try again.', 500)

    matched, conflicts, unmatched = _match_invoice_groups(parsed['groups'], keys)
    # When the parts we read don't add up to the invoice's own printed total,
    # something was misread — leave the rows unticked so applying anyway is a
    # deliberate act rather than one click on a pre-ticked form.
    totals_mismatch = (
        parsed['invoice_total'] is not None
        and abs(parsed['parsed_total'] - parsed['invoice_total']) > 0.01
    )
    return render_template(
        '_key_import_review.html',
        matched=matched,
        conflicts=conflicts,
        unmatched=unmatched,
        warnings=parsed['warnings'],
        parsed_total=parsed['parsed_total'],
        invoice_total=parsed['invoice_total'],
        totals_mismatch=totals_mismatch,
        filename=request.files['invoice'].filename,
    )


@app.route('/mobile-keys/import/apply', methods=['POST'])
def mobile_key_import_apply():
    tokens = request.form.getlist('apply')
    mark_ordered = request.form.get('mark_ordered') == '1'

    updates = []
    errors = []
    for token in tokens:
        key_id = (request.form.get(f'key_id__{token}') or '').strip()
        if not key_id:
            continue
        update = {'id': key_id}
        label = (request.form.get(f'label__{token}') or key_id)
        for field, column in INVOICE_FIELDS:
            raw = (request.form.get(f'{field}__{token}') or '').strip()
            # Blank means "leave it alone", never "clear it" — a single-part
            # invoice must not wipe a hand-typed blank part number.
            if not raw:
                continue
            if column.endswith('_cost'):
                value, err = _parse_money(raw)
                if err:
                    errors.append(f"{label}: {err}")
                    update = None
                    break
                update[column] = value
            else:
                update[column] = raw
        if update is None:
            continue
        if mark_ordered:
            update['ordered'] = True
        if len(update) > 1:
            updates.append(update)

    applied = 0
    if updates:
        try:
            applied, failures = db.bulk_update_mobile_keys(updates)
            errors.extend(f"{key_id}: {msg}" for key_id, msg in failures)
        except Exception as e:
            logger.error(f"Invoice apply failed: {e}")
            return _import_error(f'Could not save those keys: {e}', 500)

    return jsonify({
        'applied': applied,
        'selected': len(tokens),
        'errors': errors,
        'marked_ordered': mark_ordered,
    })


# ---------------------------------------------------------------------------
# Tech Performance — Xtime Tech Report
# ---------------------------------------------------------------------------

MAX_XTIME_REPORT_BYTES = 10 * 1024 * 1024
_MONTH_RE = re.compile(r'^\d{4}-\d{2}$')


def _month_label(period_start):
    """'2026-08-01' -> 'August 2026'."""
    return datetime.strptime(str(period_start)[:10], '%Y-%m-%d').strftime('%B %Y')


def _xtime_report_page(month=None, error=None, notice=None, status=200, store=None):
    """Render the report for `month` ('YYYY-MM'), defaulting to the newest upload.

    `store` (one of the roster's display stores) narrows the table and its
    total row to that store's techs; anything else shows every store.
    """
    months, report, rows, total, latest_upload = [], None, [], None, None
    try:
        months = db.list_xtime_report_months()
        for m in months:
            m['key'] = m['period_start'][:7]
            m['label'] = _month_label(m['period_start'])
        newest = max(months, key=lambda m: m.get('uploaded_at') or '', default=None)
        latest_upload = (newest or {}).get('filename')
        selected = next((m for m in months if m['key'] == month), months[0] if months else None)
        if selected:
            report = db.get_xtime_report(selected['period_start'])
    except Exception as e:
        logger.error(f"Xtime report load failed: {e}")
        error = error or 'Could not load saved reports from the database.'
        selected = None
    stores = xtime_tech_report.roster_stores()
    if store not in stores:
        store = None
    if report:
        rows = xtime_tech_report.mobile_tech_rows(report.get('techs') or [])
        if store:
            rows = [r for r in rows if r['store'] == store]
        total = xtime_tech_report.team_total(rows)
    return render_template('xtime_tech_report.html', months=months, selected=selected,
                           report=report, rows=rows, total=total, latest_upload=latest_upload,
                           stores=stores, store=store,
                           mpi_benchmark=xtime_tech_report.MPI_BENCHMARK,
                           asr_benchmark=xtime_tech_report.ASR_BENCHMARK,
                           pct_band=xtime_tech_report.pct_band,
                           mpi_bands=xtime_tech_report.MPI_BANDS,
                           asr_bands=xtime_tech_report.ASR_BANDS,
                           error=error, notice=notice), status


@app.route('/tech-performance')
def tech_performance():
    return redirect(url_for('xtime_tech_report_view'))


@app.route('/tech-performance/xtime-report')
def xtime_tech_report_view():
    month = (request.args.get('month') or '').strip()
    store = (request.args.get('store') or '').strip()
    return _xtime_report_page(month if _MONTH_RE.match(month) else None, store=store)


@app.route('/tech-performance/xtime-report/upload', methods=['POST'])
def xtime_tech_report_upload():
    upload = request.files.get('report')
    if not upload or not upload.filename:
        return _xtime_report_page(error='Pick a report file to upload.', status=400)
    if not upload.filename.lower().endswith(('.xls', '.htm', '.html')):
        return _xtime_report_page(
            error='Upload the .xls file exactly as Xtime exports it (Technician RO / ASR Report Totals).',
            status=400)
    data = upload.read(MAX_XTIME_REPORT_BYTES + 1)
    if not data:
        return _xtime_report_page(error='That file was empty.', status=400)
    if len(data) > MAX_XTIME_REPORT_BYTES:
        return _xtime_report_page(error='That file is larger than 10 MB.', status=400)
    try:
        parsed = xtime_tech_report.parse_report(data)
    except ValueError as e:
        return _xtime_report_page(error=str(e), status=400)
    except Exception as e:
        logger.error(f"Xtime report parse failed: {e}")
        return _xtime_report_page(error='Could not read that report.', status=400)

    start = parsed['period_start']
    try:
        existing = db.get_xtime_report(start.isoformat())
        db.upsert_xtime_report(start.isoformat(), parsed['period_end'].isoformat(),
                               upload.filename, parsed['techs'])
    except Exception as e:
        logger.error(f"Xtime report save failed: {e}")
        return _xtime_report_page(error=f'Could not save the report: {e}', status=500)

    label = _month_label(start)
    notice = f"{label} {'replaced' if existing else 'uploaded'}."
    found = sum(r['found'] for r in xtime_tech_report.mobile_tech_rows(parsed['techs']))
    if found < len(xtime_tech_report.MOBILE_TECHS):
        notice += f' {found} of {len(xtime_tech_report.MOBILE_TECHS)} mobile techs are in this report.'
    return _xtime_report_page(start.strftime('%Y-%m'), notice=notice)


@app.route('/tech-performance/xtime-report/<month>/delete', methods=['POST'])
def xtime_tech_report_delete(month):
    if not _MONTH_RE.match(month):
        return redirect(url_for('xtime_tech_report_view'))
    try:
        db.delete_xtime_report(f'{month}-01')
    except Exception as e:
        logger.error(f"Xtime report delete failed: {e}")
        return _xtime_report_page(month, error=f'Could not delete that month: {e}', status=500)
    return redirect(url_for('xtime_tech_report_view'))


# ---------------------------------------------------------------------------
# Tech Performance — KPI Tracker (Ford's weekly KPI export)
# ---------------------------------------------------------------------------

MAX_KPI_REPORT_BYTES = 10 * 1024 * 1024

# Report columns, left to right. `ext` columns only show in the Extended
# view; `input` columns (the numbers the team sets) get a shaded background.
KPI_COLUMNS = [
    {'key': 'name', 'label': 'Store', 'fmt': 'text'},
    {'key': 'units', 'label': 'Units Launched', 'fmt': 'int', 'input': True},
    {'key': 'techs', 'label': 'Active Technicians', 'fmt': 'int', 'input': True},
    {'key': 'offset_value', 'label': 'Offset Value', 'fmt': 'money', 'ext': True},
    {'key': 'available', 'label': 'Available', 'fmt': 'int', 'ext': True},
    {'key': 'ro', 'label': 'RO Count', 'fmt': 'int'},
    {'key': 'forecast', 'label': 'Forecast', 'fmt': 'int'},
    {'key': 'tracking', 'label': 'Tracking', 'fmt': 'int'},
    {'key': 'ros_tech_day', 'label': 'ROs / Active Tech / Day', 'fmt': 'dec'},
    {'key': 'avg_ro', 'label': 'Avg RO Value', 'fmt': 'money'},
    {'key': 'commercial_mix', 'label': 'Commercial Mix', 'fmt': 'pct'},
    {'key': 'hours', 'label': 'Hours Billed', 'fmt': 'int', 'ext': True},
    {'key': 'cp_hours', 'label': 'CP Hours', 'fmt': 'int', 'ext': True},
    {'key': 'hours_tech_day', 'label': 'Hours / Active Tech / Day', 'fmt': 'dec', 'ext': True},
    {'key': 'ro_value', 'label': 'Total RO Value', 'fmt': 'money', 'ext': True},
    {'key': 'pct_total_ro', 'label': '% of Total RO', 'fmt': 'pct', 'ext': True},
    {'key': 'total_offset', 'label': 'Total Offset', 'fmt': 'money', 'ext': True},
    {'key': 'total_revenue', 'label': 'Total Revenue', 'fmt': 'money', 'ext': True},
    {'key': 'rev_tech_day', 'label': 'Revenue / Active Tech / Day', 'fmt': 'money', 'ext': True},
    {'key': 'offset_left', 'label': 'Offset Left On Table', 'fmt': 'money', 'ext': True},
    {'key': 'visit_spend', 'label': '60 Day Visit Spend', 'fmt': 'money', 'ext': True},
]


KPI_LEADER_KEYS = ('ros_tech_day', 'avg_ro', 'commercial_mix')


def _monthly_goals(period_start, report=None):
    """One month's Monthly Goals, falling back through what came before it:
    the saved row, the newest earlier month, the figures that used to live on
    the KPI Tracker (`kpi_reports.settings`) and the Scorecard for that month,
    then the standing defaults."""
    saved = db.get_kpi_monthly_goals(period_start)
    if saved:
        return saved
    prior = db.latest_kpi_monthly_goals_before(period_start)
    if prior:
        return kpi_tracker.carry_forward_goals(prior)
    settings = (report or db.get_kpi_report(period_start) or {}).get('settings')
    goals = (db.get_kpi_scorecard(period_start) or {}).get('goals')
    if settings or goals:
        return kpi_tracker.monthly_goals_from_settings(settings, goals)
    return kpi_tracker.default_monthly_goals()


def _kpi_page(year=None, month=None, store=None, error=None, notice=None, status=200):
    """Render the KPI Tracker.

    `month` is 'YYYY-MM' or 'full' (every saved month of `year` rolled up);
    anything else falls back to the newest month of the year. `store` is a
    Ford P&A code and narrows the table to that store.
    """
    months, years, report, rows, total, latest_upload = [], [], None, [], None, None
    selected, full_year, year_reports = None, False, []
    try:
        months = db.list_kpi_report_months()
        for m in months:
            m['key'] = m['period_start'][:7]
            m['label'] = _month_label(m['period_start'])
            m['year'] = int(m['period_start'][:4])
        newest = max(months, key=lambda m: m.get('uploaded_at') or '', default=None)
        latest_upload = (newest or {}).get('filename')
        years = sorted({m['year'] for m in months}, reverse=True)
        if month and _MONTH_RE.match(month) and not year:
            year = int(month[:4])
        year = year if year in years else (years[0] if years else None)
        year_months = [m for m in months if m['year'] == year]
        if month == 'full' and year_months:
            full_year = True
            year_reports = db.get_kpi_reports_for_year(year)
        else:
            selected = next((m for m in year_months if m['key'] == month),
                            year_months[0] if year_months else None)
            if selected:
                report = db.get_kpi_report(selected['period_start'])
    except Exception as e:
        logger.error(f"KPI report load failed: {e}")
        error = error or 'Could not load saved KPI reports from the database.'
        year_months = []

    if store not in kpi_tracker.STORE_BY_CODE:
        store = None
    codes = {store} if store else None
    # Active techs and the RO forecasts come from that month's Monthly Goals.
    if report:
        monthly = _monthly_goals(report['period_start'], report)
        rows, total = kpi_tracker.month_view(report, codes,
                                             kpi_tracker.settings_from_goals(monthly),
                                             kpi_tracker.forecasts_from_goals(monthly))
    elif year_reports:
        settings_by_month, forecasts_by_month = {}, {}
        for rep in year_reports:
            key = rep['period_start'][:7]
            monthly = _monthly_goals(rep['period_start'], rep)
            settings_by_month[key] = kpi_tracker.settings_from_goals(monthly)
            forecasts_by_month[key] = kpi_tracker.forecasts_from_goals(monthly)
        rows, total = kpi_tracker.year_view(year_reports, codes,
                                            settings_by_month, forecasts_by_month)

    # Year-over-year against the same month (or the same months) last year.
    yoy = None
    if rows and year:
        try:
            cur = [report] if report else year_reports
            prior = ([db.get_kpi_report(f"{year - 1}{report['period_start'][4:10]}")] if report
                     else db.get_kpi_reports_for_year(year - 1))
            prior = [p for p in prior if p]
            # Both years' techs/offset come from their own Monthly Goals.
            by_period = {r['period_start']: kpi_tracker.settings_from_goals(
                _monthly_goals(r['period_start'], r)) for r in cur + prior}
            yoy = kpi_tracker.yoy_view(cur, prior, codes, by_period)
        except Exception as e:
            logger.error(f"KPI YoY load failed: {e}")
    # Tracking projects a month in progress to month end; a finished month or
    # a full year has nothing to project, so the column is dropped.
    in_progress = bool(report) and report['days_elapsed'] < report['work_days']
    columns = [c for c in KPI_COLUMNS if c['key'] != 'tracking' or in_progress]
    # The on-trend colour sits on Tracking while a month is running; once it's
    # finished RO Count itself is banded against Forecast. Full Year isn't banded.
    trend_col = 'tracking' if in_progress else 'ro' if report and not full_year else None
    # Stores are listed in groups by active tech count (2-tech stores, then
    # 1-tech), so like is compared with like; sorting stays within a group.
    groups = []
    if rows and not store:
        by_techs = {}
        for r in rows:
            by_techs.setdefault(r.get('techs') or 0, []).append(r)
        for n in sorted(by_techs, reverse=True):
            label = 'No Active Techs' if n == 0 else f"{n}-Tech Store{'' if len(by_techs[n]) == 1 else 's'}"
            groups.append({'label': label, 'rows': by_techs[n]})
    if len(groups) < 2:
        groups = [{'label': None, 'rows': rows}]
    # Each group's best ROs/Tech/Day, Avg RO Value and Commercial Mix get a
    # star (ties all do); a group of one has no one to lead.
    for g in groups:
        g['leaders'] = {}
        for key in KPI_LEADER_KEYS:
            vals = [r[key] for r in g['rows'] if r.get(key) is not None]
            if len(vals) > 1:
                g['leaders'][key] = max(vals)
    return render_template('kpi_tracker.html', months=months, years=years, year=year,
                           year_months=year_months, selected=selected, full_year=full_year,
                           report=report, year_reports=year_reports,
                           rows=rows, groups=groups, total=total, columns=columns, trend_col=trend_col, yoy=yoy, latest_upload=latest_upload,
                           late_close_pct=round(kpi_tracker.LATE_CLOSE_UPLIFT * 100),
                           stores=kpi_tracker.STORES, store=store,
                           store_name=kpi_tracker.STORE_BY_CODE[store]['name'] if store else None,
                           error=error, notice=notice), status


@app.route('/tech-performance/kpi-tracker')
def kpi_tracker_view():
    year = (request.args.get('year') or '').strip()
    month = (request.args.get('month') or '').strip()
    store = (request.args.get('store') or '').strip()
    return _kpi_page(int(year) if year.isdigit() else None, month, store)


def _monthly_goals_page(month=None, notice=None, error=None, status=200):
    """Monthly Goals: the month's active techs and RO forecast per store, plus
    the two company-wide goals. Feeds the KPI Tracker and the EOS Scorecard."""
    months, monthly, vans, saved = [], None, {}, False
    try:
        keys = {m['period_start'][:7] for m in db.list_kpi_report_months()}
        keys |= {p[:7] for p in db.list_kpi_monthly_goal_months()}
        keys |= {_next_month(max(keys))} if keys else {datetime.now().strftime('%Y-%m')}
        months = [{'key': k, 'label': _month_label(f'{k}-01')} for k in sorted(keys, reverse=True)]
        this_month = datetime.now().strftime('%Y-%m')
        default = this_month if any(m['key'] == this_month for m in months) else (months[0]['key'] if months else None)
        selected = month if any(m['key'] == month for m in months) else default
        if selected:
            report = db.get_kpi_report(f'{selected}-01')
            saved = bool(db.get_kpi_monthly_goals(f'{selected}-01'))
            monthly = _monthly_goals(f'{selected}-01', report)
            # A month Ford hasn't reported on yet (next month) shows the newest
            # van count we do have — the fleet carries over.
            newest = db.list_kpi_report_months()
            source = report or (db.get_kpi_report(newest[0]['period_start']) if newest else None)
            vans = {s['code']: (s.get('raw') or {}).get(kpi_tracker.K_LAUNCHED_VANS)
                    for s in (source or {}).get('stores') or []}
    except Exception as e:
        logger.error(f"Monthly goals load failed: {e}")
        error = error or 'Could not load the monthly goals from the database.'
        selected = month

    stores = [{'code': s['code'], 'name': s['name'], 'vans': vans.get(s['code']),
               **((monthly or {}).get('stores') or {}).get(s['code'], {})}
              for s in kpi_tracker.STORES]
    # Working days (weekdays less Ford's holidays) — what a forecast gets spread across.
    work_days = kpi_tracker.work_days(int(selected[:4]), int(selected[5:7])) if selected else None
    return render_template('kpi_monthly_goals.html', months=months, selected=selected,
                           stores=stores, goals=(monthly or {}).get('goals') or {}, work_days=work_days,
                           saved=saved, notice=notice, error=error), status


def send_monthly_goals_reminder():
    """Nudge the team to set this month's goals. Fired by the scheduler on the
    1st at 10am ET; a store still sitting at a 0 forecast means it isn't done,
    so a month that's already filled in sends nothing."""
    start = datetime.now().strftime('%Y-%m-01')
    monthly = _monthly_goals(start)
    stores = (monthly or {}).get('stores') or {}
    missing = [s['name'] for s in kpi_tracker.STORES
               if not (stores.get(s['code']) or {}).get('forecast')]
    if not missing:
        logger.info(f'Monthly goals for {start} are set; no reminder sent')
        return False

    month = _month_label(start)
    url = 'http://dashboard.fredbeans-mobileservice.com/tech-performance/kpi-tracker/monthly-goals'
    goals = (monthly or {}).get('goals') or {}
    unset = [label for label, key in (('Avg RO Value', 'avg_ro_value'),
                                      ('Commercial Mix', 'commercial_mix')) if not goals.get(key)]
    resend.Emails.send({
        'from': KPI_GOALS_FROM_EMAIL,
        'to': KPI_GOALS_REMINDER_TO,
        'subject': f'Set the mobile service goals for {month}',
        'html': (
            f'<p>{month} has started and the goals aren\'t set yet.</p>'
            f'<p><strong>No RO forecast yet:</strong> {", ".join(missing)}</p>'
            + (f'<p><strong>Also unset:</strong> {", ".join(unset)}</p>' if unset else '')
            + f'<p><a href="{url}">Set them on the Monthly Goals tab</a></p>'
            f'<p style="color:#888;font-size:12px">The KPI Tracker and the EOS Scorecard both '
            f'read from those goals, so their targets stay blank until this is done.</p>'
        ),
    })
    logger.info(f'Monthly goals reminder sent for {start} ({len(missing)} stores unset)')
    return True


@app.route('/tech-performance/kpi-tracker/monthly-goals')
def kpi_monthly_goals():
    month = (request.args.get('month') or '').strip()
    return _monthly_goals_page(month if _MONTH_RE.match(month) else None)


@app.route('/tech-performance/kpi-tracker/monthly-goals/<month>/save', methods=['POST'])
def kpi_monthly_goals_save(month):
    if not _MONTH_RE.match(month):
        return redirect(url_for('kpi_monthly_goals'))

    def number(raw, pct=False):
        raw = (raw or '').replace('$', '').replace(',', '').strip()
        if not raw:
            return None
        value = float(raw.rstrip('%'))
        return value / 100 if (pct or raw.endswith('%')) and value > 1 else value

    stores, goals = {}, {}
    try:
        for s in kpi_tracker.STORES:
            techs = number(request.form.get(f"techs__{s['code']}"))
            forecast = number(request.form.get(f"forecast__{s['code']}"))
            entry = {}
            if techs is not None:
                entry['active_techs'] = max(0, int(techs))
            if forecast is not None:
                entry['forecast'] = max(0, forecast)
            if entry:
                stores[s['code']] = entry
        for key, is_pct in (('avg_ro_value', False), ('commercial_mix', True)):
            value = number(request.form.get(f'goal__{key}'), is_pct)
            if value is not None:
                goals[key] = value
    except ValueError:
        return _monthly_goals_page(month, error='Techs, forecast and goals must be numbers.', status=400)
    try:
        db.upsert_kpi_monthly_goals(f'{month}-01', stores, goals)
    except Exception as e:
        logger.error(f"Monthly goals save failed: {e}")
        return _monthly_goals_page(month, error=f'Could not save the goals: {e}', status=500)
    return redirect(url_for('kpi_monthly_goals', month=month))


@app.route('/tech-performance/kpi-tracker/profitability')
def kpi_profitability():
    """Year profitability map: one row per store, one cell per month, coloured
    against what that store's techs should be producing."""
    want = (request.args.get('year') or '').strip()
    years, year, rows, totals, months, error = [], None, [], None, [], None
    try:
        uploaded = db.list_kpi_report_months()
        years = sorted({int(m['period_start'][:4]) for m in uploaded}, reverse=True)
        year = int(want) if want.isdigit() and int(want) in years else (years[0] if years else None)
        if year:
            rows, totals, months = kpi_tracker.profitability_view(db.get_kpi_reports_for_year(year))
    except Exception as e:
        logger.error(f"KPI profitability load failed: {e}")
        error = 'Could not load saved KPI reports from the database.'

    partial = next((m for m in months if totals['months'][m]['partial']), None)
    levels = sorted({r['months'][m]['techs'] for r in rows for m in r['months']} - {0})
    return render_template(
        'kpi_profitability.html', years=years, year=year, rows=rows, totals=totals,
        months=months, month_names=list(calendar.month_abbr), partial_month=partial,
        per_tech=kpi_tracker.PROFIT_PER_TECH, error=error,
        tech_levels=[{'techs': t, 'green': kpi_tracker.profit_thresholds(t)[0],
                      'yellow': kpi_tracker.profit_thresholds(t)[1]} for t in levels])


@app.route('/tech-performance/kpi-tracker/advisor-report')
def kpi_advisor_report():
    """Advisor workload by month: one row per service advisor (a store, or the
    two store pairs that share an advisor)."""
    want = (request.args.get('month') or '').strip()
    months, selected, report, rows, total, error = [], None, None, [], None, None
    try:
        months = [{'key': m['period_start'][:7], 'label': _month_label(m['period_start']),
                   'period_start': m['period_start']}
                  for m in sorted(db.list_kpi_report_months(),
                                  key=lambda m: m['period_start'], reverse=True)]
        selected = next((m for m in months if m['key'] == want), months[0] if months else None)
        if selected:
            report = db.get_kpi_report(selected['period_start'])
        if report:
            monthly = _monthly_goals(report['period_start'], report)
            rows, total = kpi_tracker.advisor_view(report, kpi_tracker.settings_from_goals(monthly))
    except Exception as e:
        logger.error(f"Advisor report load failed: {e}")
        error = 'Could not load saved KPI reports from the database.'
    in_progress = bool(report) and report['days_elapsed'] < report['work_days']
    return render_template('kpi_advisor_report.html', months=months, selected=selected,
                           report=report, rows=rows, total=total, in_progress=in_progress,
                           error=error)


def _next_month(key):
    """'2026-09' -> '2026-10'."""
    y, m = int(key[:4]), int(key[5:7])
    return f'{y + 1}-01' if m == 12 else f'{y}-{m + 1:02d}'


def _kpi_scorecard_page(month=None, notice=None, error=None, status=200):
    """EOS Scorecard for one month: a column per Monday plus EOM.

    The month list is every month with KPI data or a saved scorecard, plus the
    month after the newest so next month can be set up before data arrives.
    """
    months, card, view = [], None, None
    try:
        keys = {m['period_start'][:7] for m in db.list_kpi_report_months()}
        keys |= {p[:7] for p in db.list_kpi_scorecard_months()}
        keys |= {_next_month(max(keys))} if keys else {datetime.now().strftime('%Y-%m')}
        months = [{'key': k, 'label': _month_label(f'{k}-01')} for k in sorted(keys, reverse=True)]
        # Default to the month we're in (the one being reviewed each Thursday),
        # not the newest key — that's next month, which is there to set up early.
        this_month = datetime.now().strftime('%Y-%m')
        default = this_month if any(m['key'] == this_month for m in months) else (months[0]['key'] if months else None)
        selected = month if any(m['key'] == month for m in months) else default
        if selected:
            start = f'{selected}-01'
            card = db.get_kpi_scorecard(start)
            report = db.get_kpi_report(start)
            # Every goal but the two manual tracking cells comes from Monthly Goals.
            monthly = _monthly_goals(start, report)
            vans = sum((s.get('raw') or {}).get(kpi_tracker.K_LAUNCHED_VANS) or 0
                       for s in (report or {}).get('stores') or []) if report else None
            view = kpi_tracker.scorecard_view(
                start, db.list_kpi_report_weeks(start), report,
                kpi_tracker.settings_from_goals(monthly),
                kpi_tracker.scorecard_goals(monthly, vans), (card or {}).get('manual'))
    except Exception as e:
        logger.error(f"KPI scorecard load failed: {e}")
        error = error or 'Could not load the scorecard from the database.'
        selected = month

    return render_template('kpi_scorecard.html', months=months, selected=selected,
                           view=view, notes=(card or {}).get('notes') or {},
                           late_close_pct=round(kpi_tracker.LATE_CLOSE_UPLIFT * 100),
                           saved=bool(card), notice=notice, error=error), status


@app.route('/tech-performance/kpi-tracker/scorecard')
def kpi_scorecard():
    month = (request.args.get('month') or '').strip()
    return _kpi_scorecard_page(month if _MONTH_RE.match(month) else None)


@app.route('/tech-performance/kpi-tracker/scorecard/<month>/save', methods=['POST'])
def kpi_scorecard_save(month):
    """Save the hand-entered half: the notes, and the manual Van Count /
    Active Technicians tracking per week. The goals live in Monthly Goals."""
    if not _MONTH_RE.match(month):
        return redirect(url_for('kpi_scorecard'))
    start = f'{month}-01'

    # Percentage rows are typed as whole percents and stored as fractions.
    pct_keys = {r['key'] for s in kpi_tracker.SCORECARD_SECTIONS for r in s['rows']
                if r.get('fmt') == 'pct'}

    def number(raw, key=None):
        raw = (raw or '').replace('$', '').replace(',', '').strip()
        if not raw:
            return None
        value = float(raw.rstrip('%'))
        return value / 100 if (key in pct_keys or raw.endswith('%')) and value > 1 else value

    notes, manual = {}, {}
    try:
        for field, raw in request.form.items():
            if field.startswith('note__'):
                if raw.strip():
                    notes[field[6:]] = raw.strip()
            elif field.startswith('eom__'):
                value = number(raw, field[5:])
                if value is not None:
                    manual.setdefault(kpi_tracker.MANUAL_EOM_KEY, {})[field[5:]] = value
            elif field.startswith('manual__'):
                week, _, key = field[8:].partition('__')
                value = number(raw)
                if value is not None:
                    manual.setdefault(week, {})[key] = value
    except ValueError:
        return _kpi_scorecard_page(month, error='Tracking values must be numbers.', status=400)
    try:
        # Keep whatever goals the row already had; nothing reads them now.
        goals = (db.get_kpi_scorecard(start) or {}).get('goals') or {}
        db.upsert_kpi_scorecard(start, goals, notes, manual)
    except Exception as e:
        logger.error(f"KPI scorecard save failed: {e}")
        return _kpi_scorecard_page(month, error=f'Could not save the scorecard: {e}', status=500)
    return redirect(url_for('kpi_scorecard', month=month))


@app.route('/tech-performance/kpi-tracker/upload', methods=['POST'])
def kpi_tracker_upload():
    upload = request.files.get('report')
    if not upload or not upload.filename:
        return _kpi_page(error='Pick a KPI report file to upload.', status=400)
    if not upload.filename.lower().endswith('.xlsx'):
        return _kpi_page(error="Upload the .xlsx file exactly as Ford sends it.", status=400)
    data = upload.read(MAX_KPI_REPORT_BYTES + 1)
    if not data:
        return _kpi_page(error='That file was empty.', status=400)
    if len(data) > MAX_KPI_REPORT_BYTES:
        return _kpi_page(error='That file is larger than 10 MB.', status=400)
    try:
        parsed = kpi_tracker.parse_report(data, upload.filename)
    except ValueError as e:
        return _kpi_page(error=str(e), status=400)
    except Exception as e:
        logger.error(f"KPI report parse failed: {e}")
        return _kpi_page(error='Could not read that report.', status=400)

    saved, replaced = [], 0
    try:
        # Oldest first, so each new month can copy the settings of the one before.
        for m in sorted(parsed, key=lambda m: m['period_start']):
            start = m['period_start'].isoformat()
            existing = db.get_kpi_report(start)
            # Keep every weekly upload for the EOS Scorecard's week columns.
            if m['weekly']:
                db.upsert_kpi_report_week(start, m['as_of'].isoformat(), m['days_elapsed'],
                                          m['work_days'], upload.filename, m['stores'])
            # Re-uploading an older weekly file fills its scorecard column but
            # must not roll the month's own numbers back.
            if existing and existing['days_elapsed'] > m['days_elapsed']:
                saved.append(m)
                continue
            settings = None
            if not existing:
                settings = db.latest_kpi_settings_before(start) or kpi_tracker.default_settings()
            db.upsert_kpi_report(start, m['days_elapsed'], m['work_days'], upload.filename,
                                 m['columns'], m['stores'], settings)
            replaced += bool(existing)
            saved.append(m)
    except Exception as e:
        logger.error(f"KPI report save failed: {e}")
        return _kpi_page(error=f'Could not save the report: {e}', status=500)

    last = saved[-1]
    if len(saved) == 1:
        days = (f"{last['days_elapsed']} working days" if last['complete']
                else f"through {last['days_elapsed']} of {last['work_days']} working days")
        notice = (f"{'Replaced' if replaced else 'Saved'} "
                  f"{_month_label(last['period_start'])} ({days}).")
    else:
        years = sorted({m['period_start'].year for m in saved})
        notice = (f"Saved {len(saved)} months of {', '.join(map(str, years))}"
                  f"{f' ({replaced} replaced)' if replaced else ''}.")
    return _kpi_page(last['period_start'].year, last['period_start'].strftime('%Y-%m'), notice=notice)


@app.route('/tech-performance/kpi-tracker/<month>/delete', methods=['POST'])
def kpi_tracker_delete(month):
    if not _MONTH_RE.match(month):
        return redirect(url_for('kpi_tracker_view'))
    try:
        db.delete_kpi_report(f'{month}-01')
    except Exception as e:
        logger.error(f"KPI report delete failed: {e}")
        return _kpi_page(int(month[:4]), month, error=f'Could not delete that month: {e}', status=500)
    return redirect(url_for('kpi_tracker_view', year=month[:4]))


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 10000))
    logger.info(f"Starting Flask on port {port}")
    app.run(host='0.0.0.0', port=port, debug=False, threaded=True)
