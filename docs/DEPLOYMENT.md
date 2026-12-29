# Deployment on the hospital LAN (Windows server)

One server runs PostgreSQL, the portal and the HTTPS proxy. Every PC and phone on the LAN opens
`https://assets.chrc.local` in Chrome or Edge, so they all share the same database. Nothing is
installed on the client PCs except the certificate in step 6.

```
 PCs / phones ──HTTPS 443──> Caddy ──127.0.0.1:8000──> Waitress (HAMS) ──> PostgreSQL (localhost:5432)
                                                                        └─> D:\HAMS\backups ──copy──> NAS
```

## 0. Prepare offline packages (on a PC with internet)
- PostgreSQL 16 Windows installer, Python 3.12 installer, `caddy.exe` (Windows amd64), `nssm.exe`.
- In the project folder run `pip download -r requirements.txt -d wheels` and copy the project, including `wheels\`, to the server.

## 1. PostgreSQL
Install it as the `postgresql-x64-16` service, listening on localhost only. Then create the database and user:
```sql
CREATE ROLE hams LOGIN PASSWORD '<strong password>';
CREATE DATABASE hams OWNER hams;
\c hams
CREATE EXTENSION IF NOT EXISTS pg_trgm;   -- run as postgres; used for fast search
```

## 2. Application
```powershell
mkdir C:\HAMS\app, C:\HAMS\tools, C:\HAMS\logs, D:\HAMS\backups
# copy the project to C:\HAMS\app, caddy.exe and nssm.exe to C:\HAMS\tools
cd C:\HAMS\app
py -3.12 -m venv .venv
.venv\Scripts\pip install --no-index --find-links wheels -r requirements.txt
copy .env.example .env       # then edit: DATABASE_URL, HAMS_SECRET_KEY, backup settings
```
Allow only the service account and IT administrators to read the `.env` file:
`icacls .env /inheritance:r /grant:r "Administrators:F" "SYSTEM:R"`.

## 3. Database schema, defaults, first admin
```powershell
.venv\Scripts\flask --app wsgi db upgrade
.venv\Scripts\flask --app wsgi seed
.venv\Scripts\flask --app wsgi create-admin
.venv\Scripts\flask --app wsgi backup-keygen   # put the key in .env AND in a sealed envelope off site
```

## 4. LAN name
On the hospital DNS server, add `assets.chrc.local` pointing to the server's fixed IP address. Use a
name, not an IP: QR labels contain it (FR-16). After first sign-in, set **Settings → Portal address**
to `https://assets.chrc.local`.

## 5. Services
Run `deploy\windows\install-services.ps1` in an elevated PowerShell. It installs:
- **HAMS**: Waitress on 127.0.0.1:8000, auto-start, restarts on failure
- **HAMS-Caddy**: HTTPS on ports 443 and 80
- the **HAMS daily backup** scheduled task (01:30)
- a firewall rule allowing only ports 443 and 80 from Domain/Private networks

## 6. Trust the certificate (once)
Caddy's `tls internal` creates a local CA. Export `root.crt` (Caddy prints its path on first start;
usually under `C:\Windows\System32\config\systemprofile\AppData\Roaming\Caddy\pki\authorities\local\`).
Push it to all PCs with Group Policy (Trusted Root Certification Authorities) and install it on phones.
If the hospital already has an internal CA, issue a certificate for `assets.chrc.local` and use the
`tls cert key` line in `deploy/Caddyfile` instead.

## 7. Go-live checks (PRD §9 Phase 1 exit)
- [ ] `https://assets.chrc.local` opens from a ward PC and from a phone on hospital Wi-Fi with no certificate warning
- [ ] `http://...:8000` is NOT reachable from another PC
- [ ] Six wrong passwords lock the account; the audit log shows the attempts with the device address
- [ ] A backup file appears in `D:\HAMS\backups` and on the NAS; `restore-test` passes (docs/OPERATIONS.md)
- [ ] Data clean-up done (PRD §8): departments mapped, repeated serials resolved, test entries removed
- [ ] Sample labels scan first time on the chosen printer, scanner and phones
- [ ] Security test before go-live (PRD §7)

## Upgrading to a new version
1. Back up: `flask --app wsgi backup`. 2. `Stop-Service HAMS-Caddy, HAMS`. 3. Replace the code (keep `.env`).
4. `pip install --no-index --find-links wheels -r requirements.txt`. 5. `flask --app wsgi db upgrade`.
6. `Start-Service HAMS, HAMS-Caddy`.
