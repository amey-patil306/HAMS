# Operations

All commands run in `C:\HAMS\app` as an administrator:  `.venv\Scripts\flask --app wsgi <command>`

## Backups (PRD G2, §7: max 24 h data loss, 4 h to restore)
| What | How |
|---|---|
| Daily backup | The scheduled task runs `flask --app wsgi backup` at 01:30. It writes `hams-YYYYMMDD-HHMMSS.enc` (pg_dump, encrypted with HAMS_BACKUP_KEY) to `HAMS_BACKUP_DIR`, copies it to `HAMS_BACKUP_MIRROR_DIR` (the second device) and deletes files older than HAMS_BACKUP_KEEP_DAYS. The task fails if the copy to the second device fails. |
| Check | **Settings → Backups** lists recent files in both folders. The audit log has a `backup.created` entry for each run. |
| Daily PM generation | The scheduled task "HAMS PM generation" runs `flask --app wsgi pm-generate` at 06:00. It creates PM, calibration and safety work orders due within 30 days and is safe to re-run. Opening the PM page also triggers it, at most every 10 minutes. |
| SLA sweep (EAMS FR-4.4) | Schedule a task "HAMS SLA sweep" to run `flask --app wsgi sla-sweep` every 5–15 minutes. It auto-assigns or reassigns work orders that miss their response time and escalates those past their resolution time. Opening the ticket list also runs it, at most every 5 minutes. Safe to re-run. |
| Uploaded documents | Stored in `instance/uploads` (FR-08). Include this folder in the file-level backup of the server alongside the database backup. |
| Quarterly restore test | `flask --app wsgi restore-test D:\HAMS\backups\hams-<latest>.enc` restores into a scratch database, compares row counts with live, drops the scratch database, and writes PASSED/FAILED and the time taken to the audit log. |
| Real restore | `Stop-Service HAMS-Caddy, HAMS`, then `flask --app wsgi restore <file>`, then start the services again. |
| The key | Without HAMS_BACKUP_KEY the backups cannot be read. Keep a sealed copy away from the server (PRD §10). |

## Daily running
- Logs: `instance\logs\hams.log` (application errors), `C:\HAMS\logs\` (service and access logs).
- Health check for monitoring: `https://assets.chrc.local/health` returns `{"status":"ok"}`.
- Locked-out user: **Users → Unlock** or **Reset password** (they get a one-time password and must change it).
- Every admin locked out: run `flask --app wsgi create-admin` on the server.
- Staff leaving: **Users → Disable**. Never delete; history keeps their name.

## Data clean-up before go-live (PRD §8)
1. Create the official departments and locations (**Masters**). Mark store locations as stores.
2. Import the IT sheet (**Import**). In the preview, map each imported spelling (e.g. `PATHALOGY`) to the
   official department. The mapping is remembered for later imports.
3. Duplicate departments already entered: **Masters → Merge duplicates**.
4. Repeated serials (NYNA040936, MBGA756994, 1SC7YR3) show as warnings in the preview and on the asset
   page. Correct them on the asset.
5. Printers without a tag: leave `tag` blank in the import and an automatic tag is assigned. Print the labels.
6. Never import the original laptop sheet: it contains BitLocker recovery keys. The importer refuses
   such columns and values, but keep the file restricted anyway.

## Roles (PRD §2)
| Role | Sees | Can change |
|---|---|---|
| System Admin | everything | users, masters, settings, privacy requests, the register |
| Store / Asset Manager | all assets | register, import, move, status, labels |
| Biomedical Engineer | medical equipment, all departments (no finance) | technical fields, status |
| IT Engineer | IT assets, all departments (no finance) | technical fields, status |
| Department In-charge | own departments | location updates |
| Floor Staff | own departments, basic details only | location updates |
| Finance | all assets including cost | financial fields only |
| Quality / Auditor | everything, including the audit log | nothing |
