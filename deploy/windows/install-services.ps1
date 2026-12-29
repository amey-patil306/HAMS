# Installs HAMS and Caddy as Windows services using NSSM (https://nssm.cc, copy nssm.exe to C:\HAMS\tools).
# Run in an elevated PowerShell on the server after following docs/DEPLOYMENT.md steps 1-5.
param(
    [string]$AppDir = "C:\HAMS\app",
    [string]$Tools = "C:\HAMS\tools",
    [string]$LogDir = "C:\HAMS\logs"
)
$ErrorActionPreference = "Stop"
$nssm = Join-Path $Tools "nssm.exe"
New-Item -ItemType Directory -Force $LogDir | Out-Null

# --- Portal (Waitress) ---
& $nssm install HAMS (Join-Path $AppDir ".venv\Scripts\python.exe") "serve.py"
& $nssm set HAMS AppDirectory $AppDir
& $nssm set HAMS DisplayName "Hospital Asset Management Portal"
& $nssm set HAMS Start SERVICE_AUTO_START
& $nssm set HAMS DependOnService postgresql-x64-16
& $nssm set HAMS AppStdout (Join-Path $LogDir "hams-service.log")
& $nssm set HAMS AppStderr (Join-Path $LogDir "hams-service.log")
& $nssm set HAMS AppRotateFiles 1
& $nssm set HAMS AppRotateBytes 10485760
& $nssm set HAMS AppExit Default Restart

# --- HTTPS proxy (Caddy) ---
& $nssm install HAMS-Caddy (Join-Path $Tools "caddy.exe") "run --config `"$AppDir\deploy\Caddyfile`""
& $nssm set HAMS-Caddy DisplayName "Hospital Asset Portal HTTPS (Caddy)"
& $nssm set HAMS-Caddy Start SERVICE_AUTO_START
& $nssm set HAMS-Caddy DependOnService HAMS
& $nssm set HAMS-Caddy AppStdout (Join-Path $LogDir "caddy-service.log")
& $nssm set HAMS-Caddy AppStderr (Join-Path $LogDir "caddy-service.log")

# --- Daily encrypted backup at 01:30 ---
$action = New-ScheduledTaskAction -Execute (Join-Path $AppDir ".venv\Scripts\flask.exe") -Argument "--app wsgi backup" -WorkingDirectory $AppDir
$trigger = New-ScheduledTaskTrigger -Daily -At 1:30am
Register-ScheduledTask -TaskName "HAMS daily backup" -Action $action -Trigger $trigger -User "SYSTEM" -RunLevel Highest -Force

# --- Daily PM / calibration work-order generation at 06:00 (FR-13) ---
$action = New-ScheduledTaskAction -Execute (Join-Path $AppDir ".venv\Scripts\flask.exe") -Argument "--app wsgi pm-generate" -WorkingDirectory $AppDir
$trigger = New-ScheduledTaskTrigger -Daily -At 6:00am
Register-ScheduledTask -TaskName "HAMS PM generation" -Action $action -Trigger $trigger -User "SYSTEM" -RunLevel Highest -Force

# --- Firewall: only HTTPS/HTTP from the LAN; app port 8000 stays local ---
New-NetFirewallRule -DisplayName "HAMS HTTPS" -Direction Inbound -Protocol TCP -LocalPort 443,80 -Action Allow -Profile Domain,Private | Out-Null

Start-Service HAMS
Start-Service HAMS-Caddy
Write-Host "Done. Open https://assets.chrc.local from another PC."
