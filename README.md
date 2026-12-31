# Choithram Hospital – Asset Management Portal (HAMS)

The hospital's single register for physical assets (medical equipment, IT, furniture, electrical, vehicles).
Served on the hospital LAN over HTTPS. Every PC and phone uses it through the browser, and all of them
share one PostgreSQL database.

## Stack and why

| Layer | Choice | Reason |
|---|---|---|
| Web app | Python 3.12, Flask 3 (app factory and blueprints) | PRD §7 says to keep Python and Flask. The app is split into modules. |
| Database | PostgreSQL 16, SQLAlchemy 2, Alembic migrations | One shared database for the LAN. It enforces unique, required and linked values. Migrations are versioned (G15). |
| App server | Waitress | Production WSGI server that runs natively on Windows (gunicorn does not). |
| HTTPS | Caddy reverse proxy (`tls internal` or the hospital CA) | Passwords never cross the LAN in clear text (G1). |
| UI | Server-rendered Jinja, one CSS file and one small JS file, no CDN | Works with no internet. Strict Content-Security-Policy. Works on phones. |
| Files | openpyxl (Excel), segno (QR), python-barcode (Code 128) | Pure Python, can be bundled offline. |
| Tests | pytest: 50 tests, run on both SQLite and PostgreSQL | Permissions, status rules, import, audit and privacy (PRD §7 Quality). |

## Layout

```
app/
  __init__.py        app factory: session rules, security headers, error pages, logging
  config.py          all settings from environment / .env
  security.py        roles -> permissions, department/class scope, field visibility (FR-03)
  models/            User, masters, Asset + AssetEvent, AuditEntry, ImportBatch, Settings, PrivacyRequest
  services/          business rules, no web code: assets (FR-05/06), importer (FR-23),
                     audit (FR-24, automatic old/new capture), masters merge (FR-04), privacy (FR-25)
  blueprints/        auth, dashboard/scan, assets, masters, admin, imports, audit_log, privacy
  templates/, static/  hospital logos, header and footer carried over from the prototype
migrations/          Alembic (PostgreSQL extras: append-only audit trigger, trigram search indexes)
tests/               pytest suite
deploy/              Caddyfile, Windows service installer, optional Docker
docs/                PRD.txt (requirements), DEPLOYMENT.md, OPERATIONS.md
```

## Phase 1 status (PRD §9 "Safe foundation")

| Requirement | Delivered |
|---|---|
| FR-01 Sign-in | Named accounts. Locks for 15 minutes after 5 wrong passwords (the 6th try is refused even with the right password). Forced change of temporary passwords. Returns to the page asked for, inside the portal only. 15-minute idle logout. |
| FR-02 Users | Create, edit, disable, enable, reset and unlock. One role and many departments per user. Never deleted. The last admin is protected. A disabled or reset user's session ends on their next click. |
| FR-03 Permissions | Checked on the server for every route, export and label print. Rows are limited by department (In-charge, Staff) or by equipment class (Biomedical → medical, IT → IT). Finance and personal fields are hidden by role. Every refusal is audited. |
| FR-04 Masters | Departments, locations (building/floor/ward/room, store flag), categories and sub-categories, makes, models, suppliers. Entries are deactivated, never deleted. **Merge** moves all linked records and remembers the old spelling. |
| FR-05 Asset record | Every field in the PRD, including IT and medical-specific ones. Tags are unique ignoring case and never reused. Automatic tags (`CHRC/IT/DESKTOP/0322`). Warning on a repeated serial for the same make and model. Required fields per category. Money is stored as exact decimals. Recovery keys and passwords are refused. |
| FR-06 Status model | 7 statuses. Status changes only through recorded actions (register, move, maintenance, out of service, missing/found). A store location means In store (G9). Disposed and missing assets cannot be moved. Wrong moves are reversed by a correcting entry. |
| FR-07 Search | Search and filters on every list, sorting, 50 rows per page, export of the filtered result to Excel or CSV, type-ahead asset search. 10,000 assets: list and search pages respond in under 100 ms. |
| FR-23 Import | Template, upload, preview (add / change / unchanged / reject with reasons), mapping of unknown names (remembered as aliases), confirm in one transaction, downloadable error file, batch number on every record. Blank cells are kept unless the user chooses otherwise. |
| FR-24 Audit | Old and new values per field, person, time and device IP. Covers sign-ins, failures, exports, imports, label prints and refusals. Read-only viewer with export. A PostgreSQL trigger blocks UPDATE, DELETE and TRUNCATE. |
| FR-25 Privacy | Notice, data contact, retention table, and a request register (see, correct, erase). Erasure covers every personal field. Audit records are retained and visible only to Admin and Auditor. |
| G7 / G14 / FR-16 | QR labels hold a stable LAN URL, and scanning returns to the asset after sign-in. A large red DO-NOT-USE banner appears on out-of-service, missing, condemned or disposed assets. 75 × 25 mm labels; reprints are audited. |
| Backup, HTTPS | `flask backup` (encrypted, mirrored to a second device, pruned), `restore`, quarterly `restore-test`. Caddy HTTPS config. |

## EAMS FRS work

The EAMS Functional Requirement Specification is being added in slices; see
**docs/FRS_GAP_ANALYSIS.md** for the full mapping and build order.

| Requirement | Delivered |
|---|---|
| FR-2.1 GRN | Goods received notes with tax-inclusive or tax-exclusive prices, GST per line, optional input-tax credit, freight and installation spread by value, a check against the invoice total, and serial numbers per unit. Posting creates one tagged asset per unit. |
| FR-2.2 CWIP | Received assets stay *Pending commissioning (CWIP)*. They are not depreciated and get no PM work orders. The CWIP register shows how long each asset has waited and the total value. |
| FR-2.3 Commissioning | Safety, electrical/pressure, functional, accessories and training checks, plus baseline readings and the warranty card (or a reason there is none). A pass sets the capitalisation date (depreciation starts), the warranty dates and the installed location. A fail is kept on record. |
| FR-6.1–6.3 Spare parts | Parts, stock points, lots by batch and expiry, bins and reorder levels with order suggestions. Reserve, issue (first-expiry-first-out; expired stock is never issued) and return unused spares on tickets and work orders. Issues are charged to the asset's department with the stock-point markup, capped at MRP. Append-only stock ledger; low-stock and expiry alerts. GRN consumable lines are received into stock. |
| FR-7.1, 7.3, 4.3–4.5 Work orders | FRS lifecycle Requested → Approved → Assigned → In progress → Pending parts / vendor → Completed → QA verified → Closed, each step role-gated; Critical faults may start before approval. Technician, QA, custodian and supervisor sign-offs. SLA clocks by criticality, paused while pending parts; `flask sla-sweep` auto-assigns, reassigns and escalates. Symptom / failure-mode / cause / remedy codes, 5-Why, fishbone, CAPA link. Skill matrix on assignment. New roles: Maintenance Planner, Calibration / QA Engineer. |
| FR-5.1, 5.2 Calibration & QA | Plans carry numeric tolerances; calibrations record as-found / as-left readings, the reference standard (in-house instrument that must itself be in calibration, or an external standard with a valid certificate) and certificate expiry. New status *Quarantined / On hold*: QA hold and release tags; safety-critical equipment (High criticality or a safety-critical category) with overdue calibration is held automatically and cannot return to service. An as-found reading out of tolerance opens an OOT investigation listing calibrations done with the instrument and its use since the last pass, for QA decision and closure. Calibration register with Calibration overdue % KPI. |
| FR-4.1, 4.2 Meter PM & photo proof | Log operating hours, cycles or km per asset (readings never go down except on a recorded meter reset). Plans can be due by calendar, by meter, or whichever comes first; the due date is projected from the last 90 days' usage and pulled to today once the meter reaches the due reading. Checklist steps written `[photo] …` need a photo before the work can be recorded. |
| FR-1.3, 6.3, 6.5, KPIs | Components and sub-assemblies installed in a parent asset; recommended-spares BOM per model or asset (shown with stock on the asset page and the spares panel); DMS document links with revisions; an overdue component calibration holds a safety-critical parent. Reports: total cost of ownership by asset and by category (capitalised cost + labour at the Settings rate + spares + external service + AMC share − salvage), spares chargeback by department, and Maintenance KPIs (MTBF, MTTR, PM compliance, calibration overdue, spare stockout rate, TCO). Labour minutes can be recorded on breakdowns and PM work. |
| FR-3.2, 5.3 Swaps, claims, vendors | A stand-in unit of the same category takes a primary's place while it is away for calibration or repair; restoring puts both back automatically (blocked while the primary is unserviceable or overdue for calibration); due-back alerts. Warranty and AMC / CMC claims with coverage checks, vendor response against the contract SLA, resolution and recoveries; vendor scorecard. New status *Idle / Standby*. |
| FR-4.6, 4.7, 6.4 Telemetry & UOP | Gateways post readings to `POST /api/v1/telemetry` with an API key issued by an admin on *Telemetry* (only its hash is stored). Hours / cycles / km feed the meter ledger; other metrics are checked against threshold rules per model or asset, which breach after N consecutive readings outside limits and raise an alert or a draft breakdown ticket. Categories can depreciate by units of production on a meter. |

## Phase 2 and 3 status

| Requirement | Delivered |
|---|---|
| FR-12 Tickets | Report a fault from the scan page in under a minute, with an optional photo. Flow: Open → Assigned → In progress → Waiting → Resolved → Closed. The **reporter confirms** closure or re-opens the ticket. Response, repair and downtime times are worked out automatically. The asset is Under maintenance while any ticket is open, then goes back to In use / In store (Out of service stays). |
| FR-13 PM / calibration / safety | Plans per model or per asset, every N days or months, with a checklist. Work orders are created 30 days ahead, from the scheduled `pm-generate` job and from page views. Completion records pass/fail per item, the engineer, and the certificate number (required for calibration and safety) and file. The next due date counts from the day the work was done. A **failed calibration or safety test sets the asset Out of service and opens a High ticket**. |
| FR-14 AMC / CMC | Contracts with supplier, period, value (Finance only), visits per year, response time and covered assets. Visits are recorded. Alerts at 90, 60 and 30 days before expiry and for missed visits. |
| FR-15 Incidents / recalls | Recalls select units by make, model and serial range (with a preview). Affected units can be set Out of service in one step and show a red warning when scanned. A per-unit action is required for each one. Closure needs every unit closed **and** a second person's approval. |
| FR-08 Attachments | PDF, JPG and PNG up to 10 MB. The type is checked from the file content, not the file name. Files are attached to assets, tickets, work orders, contracts, incidents and disposals. Replacing a file keeps the earlier versions. Downloads follow the permissions of the parent record and are audited. |
| FR-09 Transfers | Request → **In transit** → the receiving In-charge (or Store) accepts or rejects. The requester cannot accept their own request. Loans have a return date, are flagged when overdue, and the return is recorded. |
| FR-10 Verification | Pick a department or location, scan continuously, and see Found / Not found / Belongs elsewhere live. Sign-off by the In-charge freezes the result. Each scan also updates last-seen. |
| FR-11 Disposal | Request (reason and engineer assessment) → approval by a **different person**; **Finance** approves when the book value is above the limit (setting) → Condemned → completed with method, value realised and buyer. A certificate upload is required, and **IT assets need data-wipe confirmation** → Disposed. |
| FR-18 Not seen | Assets not seen for N days (setting): a dashboard tile and an asset list filter. |
| FR-19 Alerts | Live alert centre: warranty, PM / calibration due and overdue, old or critical tickets, open recalls, contract expiry and missed visits, overdue loans, transfers and disposals waiting for you. Acknowledgement is per user. Overdue items on High-criticality equipment **escalate** after N days. |
| FR-20 Depreciation | SLM or WDV with residual % and useful life per category (an asset's own life overrides it). Calculated by Indian financial year: opening, additions, depreciation, disposals, closing and gain/loss. **Year close freezes a snapshot**, so later edits never change a closed year. |
| FR-21 Reports | Register, equipment history, PM compliance, breakdown and downtime, AMC, incidents, movement, verification, disposal, depreciation and audit. Each report has filters, is limited to the user's scope, and exports to **Excel and PDF** with a header, who prepared it, when, and "page x of y". |
| FR-22 Dashboard | PM compliance this month, overdue calibration, open breakdowns, 30-day downtime, uptime and MTTR, contracts ending, not-seen assets, and the status tiles. |

### Demo data (development only)

`flask --app wsgi demo-data` adds 23 medical devices with fictional makes, a user for every role,
PM and calibration history (including a failed calibration), tickets in each state, an AMC with
missed visits, a manufacturer recall, a loan transfer, a disposal request and a verification. It
refuses to run unless `HAMS_ENV=development`. The demo users share `DEMO_PASSWORD` from `app/demo.py`.

## Local setup (development)

These steps run the portal on one PC for development or a demo. To install it on the hospital
server, follow **docs/DEPLOYMENT.md** instead.

### 1. Prerequisites

- **Python 3.12** (`python --version`)
- **PostgreSQL 16**: either a local install, or Docker (step 2)
- Git or a copy of this folder

### 2. Start a PostgreSQL database

With Docker (easiest):

```powershell
docker run -d --name hams-pg -p 55432:5432 `
  -e POSTGRES_USER=hams -e POSTGRES_PASSWORD=hams -e POSTGRES_DB=hams postgres:16
# optional, for running the tests on PostgreSQL:
docker exec hams-pg createdb -U hams hams_test
```

With a local PostgreSQL install, create the user and database in `psql` as the `postgres` user:

```sql
CREATE USER hams WITH PASSWORD 'hams';
CREATE DATABASE hams OWNER hams;
CREATE DATABASE hams_test OWNER hams;   -- optional, for tests
```

> Without PostgreSQL the app falls back to a SQLite file in `instance/`. That is enough for a
> quick look, but the audit trigger and trigram search exist only on PostgreSQL.

### 3. Install the Python packages

```powershell
cd C:\path\to\HAMS
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
```

### 4. Configure `.env`

```powershell
copy .env.example .env
```

Edit `.env` and change these values for development (leave the backup settings empty):

```ini
HAMS_ENV=development
DATABASE_URL=postgresql+psycopg://hams:hams@localhost:55432/hams   # port 5432 for a local install
HAMS_SECURE_COOKIES=false     # plain http://127.0.0.1 has no HTTPS, so secure cookies would block sign-in
HAMS_PROXY_COUNT=0            # no Caddy in front during development
HAMS_SECRET_KEY=              # may stay empty: a key is created once in instance/secret_key
```

### 5. Create the tables, defaults and first admin

```powershell
.venv\Scripts\flask --app wsgi db upgrade      # create or upgrade the schema
.venv\Scripts\flask --app wsgi seed            # default masters and settings
.venv\Scripts\flask --app wsgi create-admin    # asks for username, full name and password
.venv\Scripts\flask --app wsgi demo-data       # optional: demo users and sample assets (development only)
```

### 6. Run the app

```powershell
.venv\Scripts\python serve.py
```

Open <http://127.0.0.1:8000> and sign in with the admin you created (or a demo user; see
"Demo data" above).

### 7. Run the tests

```powershell
.venv\Scripts\python -m pytest                    # on in-memory SQLite
$env:TEST_DATABASE_URL = "postgresql+psycopg://hams:hams@localhost:55432/hams_test"
.venv\Scripts\python -m pytest                    # on PostgreSQL
```

### Troubleshooting

| Problem | Fix |
|---|---|
| Sign-in page reloads and you stay signed out | `HAMS_SECURE_COOKIES=false` is missing in `.env` (only for plain http). |
| `connection refused` on `db upgrade` | PostgreSQL is not running, or the port in `DATABASE_URL` is wrong (`docker start hams-pg`). |
| `demo-data` refuses to run | Set `HAMS_ENV=development`. |
| Every admin is locked out | Run `flask --app wsgi create-admin` again with a new username. |

### Changing the data model

Edit `app/models`, then run `.venv\Scripts\flask --app wsgi db migrate -m "describe the change"`.
Review the generated file in `migrations/versions`, then run `db upgrade`.

See **docs/DEPLOYMENT.md** to install on the server and **docs/OPERATIONS.md** for backups and daily running.
