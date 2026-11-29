# Candy Dash — Production Handoff & Developer Guide

## Overview
**Candy Dash** is the live route-planning, customer, invoicing, and accounting web application for **Northern Sweet Supply** (`https://northernsweetsupply.ca`). It is used daily by delivery drivers on mobile (often in rural Northern Ontario cell dead zones) and by office staff / bookkeepers on desktop.

> **Production Safety Rules**
> 1. **This app is live in production with real financial records.** Zero data loss is non-negotiable.
> 2. **Never push to `main` without explicit approval** — pushes to `main` automatically build and deploy to Railway.
> 3. **Avoid schema migrations unless explicitly approved.** Backup archives (`manifest.json`) enforce an exact Alembic revision match (`c3d4e5f6a7b8`) on restore.

---

## Tech Stack
- **Backend**: Python 3.12 (Railway) / Flask 3.x, SQLAlchemy 2.0.x (`>=2.0.36,<2.1`), Flask-SQLAlchemy, Flask-Migrate (Alembic), Flask-Login, Flask-WTF (CSRF), Flask-Limiter
- **Database**: PostgreSQL 18 (Railway production via `psycopg2`), SQLite (local dev & tests with `PRAGMA foreign_keys=ON`)
- **Frontend**: Tailwind CSS 4.x, Alpine.js, HTMX, Chart.js (all vendored locally in `static/vendor/`, CSP-safe, self-hosted Inter font)
- **PDF & Exports**: ReportLab (branded receipts, invoices, POs, customer statements, HST/sales reports), OpenPyXL (typed Excel exports), CSV (formula-injection sanitized)
- **Email**: Resend (`app/mail.py`) for backups, customer statements, and payment receipts
- **Offline / PWA**: Network-first service worker (`/sw.js` → `static/sw.js`) + global offline banner (`#offline-banner`)
- **CI & Deploy**: GitHub Actions (`.github/workflows/test.yml`) + Railway Nixpacks (`nixpacks.toml`, `railway.toml`)

---

## Project Structure
```text
app/
  __init__.py          # App factory, psycopg2 URL normalization, CSP/security headers, /health, /sw.js
  models.py            # 12 SQLAlchemy models (Customer, Payment, Invoice, RouteStop, Purchase, etc.)
  recompute.py         # Single source of truth for balance & invoice status replay
  reconcile.py         # Historical balance reconciliation helper (PRE_SYSTEM_DATE)
  backup.py            # Full zip backup, verify_backup(), restore_backup(), persisted .session_epoch
  mail.py              # Outbound email via Resend
  cli.py               # Flask CLI: backup now/verify/restore, mail send-test, reconcile-balances
  helpers.py           # Auth decorators, local_today()/local_day_bounds(), ReportLab PDFs, CSV/XLSX exports
  init_db.py           # Table bootstrap, default admin creation, safe legacy demo deactivation
  routes/              # 16 blueprints (customers, route, planner, balances, reports, bookkeeper, admin, etc.)
templates/             # 38 Jinja2 templates (base.html, partials/, auth/, reports/, admin/, public/)
static/
  css/app.css          # Theme variables & print stylesheet
  js/app.js            # Global search, payment modal, toasts, HTMX CSRF/error hooks, offline banner + SW reg
  sw.js                # Network-first service worker (caches /static/* and /route only; clears on logout)
  vendor/              # Self-hosted Alpine.js, HTMX, Chart.js
migrations/versions/   # Alembic migrations (current head: c3d4e5f6a7b8)
tests/                 # 105 pytest tests (conftest.py enforces SQLite PRAGMA foreign_keys=ON)
.github/workflows/     # test.yml — runs pytest, py3.12 compileall, Jinja compile, wsgi import on push/PR
```

---

## Core Financial & Domain Invariants

### Balance & Invoice Replay (`app/recompute.py`)
- **Single source of truth**: All payment/invoice creates, edits, voids, deletions, and balance adjustments recalculate `Customer.balance` and `Invoice.status` via `recompute_customer(customer_id)` (chronological replay with FIFO allocation and overpayment flooring at `$0.00`).
- **Partial payments & running balances**: Use `invoice_remaining_amount()` and `payment_running_balances()` — never reconstruct balances via ad-hoc arithmetic.
- **Historical adjustments**: Backdated opening/balancing entries use `PRE_SYSTEM_DATE` so they sort strictly before operational history.
- **Row locking & idempotency**:
  - Balance mutations lock the customer row with `.with_for_update()`.
  - Payment submissions (both `/customers/<id>/payment` and `/route/stop/<id>/complete`) enforce a **10-second duplicate-submission guard** to protect against mobile double-taps/retries.
  - Before deleting a `Payment` in PostgreSQL, always detach `Invoice.paid_by_payment_id` references first so FK constraints never fail.
- **Sales vs. Collections**:
  - `Payment.amount_sold` / non-void `Invoice.amount` = **Sales** (goods delivered).
  - `Payment.amount` = **Collections** (money received).
  - Never sum Sales and Collections together.
- **Ontario HST (13%)**:
  - Sales are entered tax-inclusive (`Net = Gross / 1.13`, `HST = Gross - Net`). Tax-exempt customers carry `$0.00` HST.
  - The HST report also displays an informational *Purchases & Estimated ITCs (Reference)* card without modifying HST Collected.
  - Void invoices (`Invoice.status == "void"`) are excluded from all reports and balance calculations.
- **Aging buckets**: Calculated from the oldest unpaid invoice date (not last payment date).

### Timezones (`America/Toronto`)
- Business dates use `TZ_DISPLAY = ZoneInfo(os.environ.get("TZ_DISPLAY", "America/Toronto"))`.
- Always use `local_today()` and `local_day_bounds(start_d, end_d)` in backend queries (never `date.today()` or naive UTC cutoffs).
- In browser JS, build `YYYY-MM-DD` from local `getFullYear()/getMonth()/getDate()` — never `.toISOString().slice(0, 10)`, which rolls over early in the evening Eastern time.

### Authorization & Security
- **Roles** (`VALID_ROLES`): `owner`, `admin`, `bookkeeper`.
  - `@admin_required` → `owner` + `admin`
  - `@staff_required` → all authenticated staff (`owner`, `admin`, `bookkeeper`)
  - Demo mode has been retired; `init_db.py` deactivates any legacy `role="demo"` rows without deleting them (preserving FKs), and `load_user` rejects inactive accounts.
- **CSRF & Cookies**: Global `Flask-WTF` CSRF protection on every POST form (including public `/contact`) and HTMX `X-CSRFToken` header. Production enforces `SESSION_COOKIE_SECURE`, `REMEMBER_COOKIE_SECURE`, `HTTPONLY`, `SameSite=Lax`, HSTS, and CSP.
- **Backups & Sessions**: Restore preflights zip paths and enforces a 64 MB uncompressed zip-bomb cap. Restoring rotates the session secret and persists `.session_epoch` under `instance/backups/` so Gunicorn worker recycles don't revive pre-restore cookies.
- **Redirects**: Always pass user-supplied `next`/referrer URLs through `safe_redirect()` (blocks cross-origin, backslash, and control-character redirects).

### Frontend, PDF & Export Conventions
- **Theme utilities**: Use `theme-input`, `bg-panel`, `bg-panel-hover`, `border-app`, `text-muted` (defined in `static/css/app.css`). Avoid hardcoded `bg-gray-700 border-gray-600`.
- **Alpine quoting**: Whenever embedding dynamic strings in Alpine `x-data` or `onsubmit="return confirm(...)"`, use single-quoted HTML attributes with `|tojson` so apostrophes (e.g., `"Hiker's Mix"`) don't break JS parsing.
- **Mobile ergonomics**: `inputmode="decimal"` on money fields, `inputmode="tel"` on phones, `min-h-[44px]` touch targets, submit buttons disabled during submission (`hx-disabled-elt="this"` or Alpine `submitting`).
- **ReportLab PDFs**: Always XML-escape user text (`xml.sax.saxutils.escape`) inside `Paragraph()` so `&` in store names never crashes PDF rendering.
- **Exports**: Format currency to 2 decimal places (`f"{val:.2f}"`), sanitize CSV values against formula injection (`sanitize_csv_value`), and use `xlsx_response` for typed Excel columns (currency, integer, date, text).

---

## Production Operations (Railway)

### Project & Services
- **Railway Project**: `Northern Sweet Supply` (`production` environment)
  - `candy-dash` — Web service (`northernsweetsupply.ca`), Nixpacks build, healthcheck `/health` (300s timeout).
  - `Postgres` — Managed PostgreSQL 18 with persistent volume (`/var/lib/postgresql/data`).
  - `candy-cron` — Dedicated cron service slot (see Daily Backups below).
- **Start command** (`nixpacks.toml`):
  ```bash
  flask db upgrade && gunicorn wsgi:app --workers 1 --threads 4 --timeout 120 --max-requests 1200 --max-requests-jitter 200 --bind 0.0.0.0:$PORT
  ```
- **Postgres driver note**: `app/__init__.py` explicitly rewrites `postgres://` and `postgresql://` → `postgresql+psycopg2://` and `requirements.txt` pins `SQLAlchemy>=2.0.36,<2.1` so `psycopg2` is always used cleanly.

### Required Production Environment Variables
*(Names only — values live in Railway Variables)*
- `DATABASE_URL` — PostgreSQL connection string
- `SECRET_KEY` — Flask session signing secret (required when `FLASK_ENV != development`)
- `FLASK_ENV` — `production`
- `ADMIN_PASSWORD` — Initial admin password (only used when creating the very first user on an empty DB)
- `RESEND_API_KEY`, `RESEND_FROM`, `BACKUP_EMAIL_TO` — Outbound email (statements, receipts, backups)
- Optional: `TZ_DISPLAY` (defaults to `America/Toronto`), `COMPANY_HST_NUMBER`, `COMPANY_ADDRESS`, `SENTRY_DSN`, `RATELIMIT_STORAGE_URI`

### Useful CLI & Operations Commands
```bash
# Verify production health
curl -sS https://northernsweetsupply.ca/health

# Generate, verify, and email a full restorable backup zip
flask backup now

# Generate a local backup without emailing, then verify its integrity
flask backup now --no-email --out backup.zip
flask backup verify backup.zip

# Restore a backup zip (DESTRUCTIVE — saves pre-restore snapshot first)
flask backup restore backup.zip --confirm RESTORE

# Dry-run or apply balance reconciliation
flask reconcile-balances
flask reconcile-balances --apply

# Test Resend email delivery
flask mail send-test
```

### Activating Automated Daily Off-Site Backups (`candy-cron`)
`RESEND_API_KEY`, `RESEND_FROM`, and `BACKUP_EMAIL_TO` are already configured on `candy-dash`. To enable automated nightly backups on the existing `candy-cron` Railway service:
1. Connect `candy-cron` to repo `Kathail/candy-dash` (`main` branch).
2. Share variables from `candy-dash`: `DATABASE_URL`, `SECRET_KEY`, `FLASK_ENV`, `RESEND_API_KEY`, `RESEND_FROM`, `BACKUP_EMAIL_TO`.
3. Set **Start Command**: `flask backup now`
4. Set **Cron Schedule**: `0 7 * * *` (daily at 2:00/3:00 AM Eastern).

---

## Local Development & Testing

```bash
# Run locally (uses local SQLite DB in instance/candy_route.db)
FLASK_ENV=development FLASK_DEBUG=1 .venv/bin/flask run --port 5000

# Run full test suite (105 tests, SQLite with foreign keys enforced)
.venv/bin/pytest -q
```

### Pre-Push Verification Checklist
1. `.venv/bin/pytest -q` — all tests pass with zero errors.
2. `python3.12 -m compileall -q app wsgi.py` — matches Railway's Python 3.12 runtime.
3. Compile all Jinja2 templates (`templates/**/*.html`) and verify `FLASK_ENV=production SECRET_KEY=test gunicorn wsgi:app --check-config`.
4. Confirm Alembic head is clean (`FLASK_APP=wsgi.py .venv/bin/flask db heads` → `c3d4e5f6a7b8`) and no unintended migrations were added.
5. Get explicit user approval before running `git push origin main`, then verify Railway deploy status (`railway deployment list -s candy-dash`) and `GET /health` (`200 OK`).
