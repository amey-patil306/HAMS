"""Operational commands:  flask --app wsgi <command>

  create-admin       first System Admin account
  seed               default categories and a main store location
  backup             encrypted database backup to BACKUP_DIR and the mirror (second device)
  backup-keygen      make a backup encryption key
  restore FILE       restore a backup over the configured database (asks for confirmation)
  restore-test FILE  restore into a scratch database, compare row counts, drop it (quarterly test)
  pm-generate        create PM / calibration / safety work orders due in the next 30 days (run daily)
  demo-data          fill a DEVELOPMENT database with demo records
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

import click
from cryptography.fernet import Fernet, InvalidToken
from flask import Flask, current_app
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from .extensions import db
from .models import AssetClass, Category, Location, Role, User
from .services import audit

KEY_TABLES = ["asset", "asset_event", "app_user", "department", "location", "category", "audit_entry"]


def register_cli(app: Flask) -> None:
    from .demo import demo_data
    for cmd in (create_admin, seed, backup, backup_keygen, restore, restore_test, pm_generate, sla_sweep, demo_data):
        app.cli.add_command(cmd)


@click.command("create-admin")
@click.option("--username", prompt=True)
@click.option("--full-name", prompt="Full name")
@click.password_option(confirmation_prompt=True)
def create_admin(username, full_name, password):
    """Create a System Admin (use for the first account, or if every admin is locked out)."""
    from .blueprints.auth import password_problems
    if db.session.execute(select(User).where(func.lower(User.username) == username.lower())).first():
        raise click.ClickException("That username exists.")
    user = User(username=username.strip(), full_name=full_name.strip(), role=Role.ADMIN.value)
    if problems := password_problems(user, password, password):
        raise click.ClickException("Password needs: " + "; ".join(problems))
    user.set_password(password, temporary=False)
    with audit.system_actor("cli"):
        db.session.add(user)
        db.session.flush()
        audit.log("user.created", entity=user, summary="System Admin created from the command line")
        db.session.commit()
    click.echo(f"System Admin '{username}' created.")


DEFAULT_CATEGORIES = [
    ("Medical equipment", "MED", AssetClass.MEDICAL, 13, "High", ["serial_no"], []),
    ("IT", "IT", AssetClass.IT, 3, "Medium", [],
     [("Desktop", "DESKTOP"), ("Monitor", "MONITOR"), ("Laptop", "LAPTOP"), ("Printer", "PRINTER"),
      ("UPS", "UPS"), ("Scanner", "SCANNER"), ("Network device", "NETWORK"), ("Server", "SERVER")]),
    ("Furniture", "FUR", AssetClass.FURNITURE, 10, "Low", [], []),
    ("Electrical", "ELE", AssetClass.ELECTRICAL, 10, "Medium", [], []),
    ("Vehicle", "VEH", AssetClass.VEHICLE, 8, "Medium", [], []),
    ("Other", "OTH", AssetClass.OTHER, 10, "Low", [], []),
]


@click.command("seed")
def seed():
    """Add default categories and a main store if they are missing (safe to re-run)."""
    added = 0
    with audit.system_actor("cli"):
        for name, code, cls, life, crit, required, subs in DEFAULT_CATEGORIES:
            cat = db.session.execute(select(Category).where(func.lower(Category.name) == name.lower(),
                                                            Category.parent_id.is_(None))).scalar_one_or_none()
            if cat is None:
                cat = Category(name=name, code=code, asset_class=cls.value, useful_life_years=life,
                               default_criticality=crit, required_fields=required)
                db.session.add(cat)
                db.session.flush()
                added += 1
            for sname, scode in subs:
                exists = db.session.execute(select(Category).where(Category.parent_id == cat.id,
                                                                   func.lower(Category.name) == sname.lower())).first()
                if not exists:
                    db.session.add(Category(name=sname, code=scode, parent_id=cat.id, asset_class=cls.value,
                                            useful_life_years=life))
                    added += 1
        if not db.session.execute(select(Location).where(Location.is_store.is_(True))).first():
            db.session.add(Location(building="Main Store", is_store=True))
            added += 1
        db.session.commit()
    click.echo(f"Seed complete: {added} entries added.")


@click.command("pm-generate")
def pm_generate():
    """Create work orders due within 30 days (FR-13). Schedule daily; safe to re-run."""
    from .services import pm
    with audit.system_actor("scheduler"):
        n = pm.generate()
        db.session.commit()
    click.echo(f"{n} work order(s) created.")


@click.command("sla-sweep")
def sla_sweep():
    """EAMS FR-4.4: auto-assign / reassign and escalate work orders past their SLA. Schedule every 5-15 minutes."""
    from .services import sla
    counts = sla.sweep()
    db.session.commit()
    click.echo(f"{counts['assigned']} auto-assigned, {counts['reassigned']} reassigned, {counts['escalated']} escalation(s).")


# ----------------------------------------------------------------------------- backups

def _fernet() -> Fernet:
    key = current_app.config["BACKUP_KEY"]
    if not key:
        raise click.ClickException("HAMS_BACKUP_KEY is not set. Run 'flask backup-keygen' and store the key "
                                   "in the .env file AND in a sealed envelope / password manager.")
    try:
        return Fernet(key.encode())
    except ValueError:
        raise click.ClickException("HAMS_BACKUP_KEY is not a valid key.") from None


def _pg_tool(name: str) -> str:
    bin_dir = current_app.config["PG_BIN_DIR"]
    exe = name + (".exe" if os.name == "nt" else "")
    if bin_dir:
        return str(Path(bin_dir) / exe)
    found = shutil.which(name)
    if not found:
        raise click.ClickException(f"{name} not found. Set HAMS_PG_BIN_DIR to PostgreSQL's bin folder.")
    return found


def _pg_env(url) -> tuple[list[str], dict]:
    env = dict(os.environ)
    if url.password:
        env["PGPASSWORD"] = url.password
    args = ["-h", url.host or "localhost", "-p", str(url.port or 5432), "-U", url.username or "postgres"]
    return args, env


@click.command("backup-keygen")
def backup_keygen():
    click.echo(Fernet.generate_key().decode())
    click.echo("Put this in .env as HAMS_BACKUP_KEY=... and keep a sealed copy off the server. "
               "Without it backups cannot be restored.", err=True)


@click.command("backup")
def backup():
    """Encrypted backup. Schedule daily (docs/OPERATIONS.md)."""
    cfg = current_app.config
    f = _fernet()
    url = make_url(cfg["SQLALCHEMY_DATABASE_URI"])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(cfg["BACKUP_DIR"])
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "dump"
        if url.get_backend_name() == "postgresql":
            args, env = _pg_env(url)
            cmd = [_pg_tool("pg_dump"), *args, "-Fc", "--no-owner", "-f", str(raw), url.database]
            res = subprocess.run(cmd, env=env, capture_output=True, text=True)
            if res.returncode != 0:
                raise click.ClickException("pg_dump failed: " + res.stderr.strip())
        elif url.get_backend_name() == "sqlite":
            import sqlite3
            src = sqlite3.connect(url.database)
            dst = sqlite3.connect(raw)
            src.backup(dst)
            src.close()
            dst.close()
        else:
            raise click.ClickException("Unsupported database for backup.")
        uploads = Path(cfg["INSTANCE_DIR"]) / "uploads"
        target = out_dir / f"hams-{stamp}.enc"
        target.write_bytes(f.encrypt(raw.read_bytes()))
        if uploads.exists() and any(uploads.iterdir()):
            arch = shutil.make_archive(str(Path(tmp) / "uploads"), "zip", uploads)
            (out_dir / f"hams-{stamp}-uploads.zip.enc").write_bytes(f.encrypt(Path(arch).read_bytes()))
    copied = []
    mirror = cfg["BACKUP_MIRROR_DIR"]
    if mirror:
        try:
            Path(mirror).mkdir(parents=True, exist_ok=True)
            for p in out_dir.glob(f"hams-{stamp}*"):
                shutil.copy2(p, Path(mirror) / p.name)
                copied.append(p.name)
        except OSError as e:
            click.echo(f"WARNING: could not copy to second device {mirror}: {e}", err=True)
    _prune(out_dir, cfg["BACKUP_KEEP_DAYS"])
    if mirror and copied:
        _prune(Path(mirror), cfg["BACKUP_KEEP_DAYS"])
    with audit.system_actor("backup"):
        audit.log("backup.created", summary=f"{target.name} ({target.stat().st_size} bytes)",
                  context={"mirror": bool(copied)}, commit=True)
    click.echo(f"Backup written: {target}" + (f" (copied to {mirror})" if copied else ""))
    if mirror and not copied:
        raise SystemExit(2)  # make the scheduled task show as failed


def _prune(folder: Path, keep_days: int):
    cutoff = time.time() - keep_days * 86400
    for p in folder.glob("hams-*.enc"):
        if p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)


def _decrypt_to(path: str, dest: Path):
    try:
        dest.write_bytes(_fernet().decrypt(Path(path).read_bytes()))
    except InvalidToken:
        raise click.ClickException("Cannot decrypt: wrong HAMS_BACKUP_KEY or damaged file.") from None


def _restore_into(dump: Path, url):
    args, env = _pg_env(url)
    cmd = [_pg_tool("pg_restore"), *args, "--clean", "--if-exists", "--no-owner", "-d", url.database, str(dump)]
    res = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if res.returncode != 0:
        raise click.ClickException("pg_restore failed: " + res.stderr.strip()[-2000:])


def _counts(engine) -> dict[str, int]:
    with engine.connect() as c:
        return {t: c.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one() for t in KEY_TABLES}


@click.command("restore")
@click.argument("backup_file")
@click.option("--yes", is_flag=True, help="Do not ask for confirmation.")
def restore(backup_file, yes):
    """Restore a backup OVER the configured database. Stop the portal service first."""
    url = make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])
    if url.get_backend_name() != "postgresql":
        raise click.ClickException("Restore is for PostgreSQL. For SQLite, decrypt and copy the file.")
    if not yes:
        click.confirm(f"This REPLACES all data in database '{url.database}' on {url.host}. Continue?", abort=True)
    with tempfile.TemporaryDirectory() as tmp:
        dump = Path(tmp) / "dump"
        _decrypt_to(backup_file, dump)
        db.session.remove()
        db.engine.dispose()
        _restore_into(dump, url)
    with audit.system_actor("restore"):
        audit.log("backup.restored", summary=Path(backup_file).name, commit=True)
    click.echo("Restore finished. Start the portal service again.")


@click.command("restore-test")
@click.argument("backup_file")
def restore_test(backup_file):
    """Quarterly restore test: restore into a scratch database and compare row counts."""
    url = make_url(current_app.config["SQLALCHEMY_DATABASE_URI"])
    if url.get_backend_name() != "postgresql":
        raise click.ClickException("restore-test needs PostgreSQL.")
    scratch = f"{url.database}_restore_test"
    admin_engine = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    started = time.time()
    with admin_engine.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{scratch}"'))
        c.execute(text(f'CREATE DATABASE "{scratch}"'))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            dump = Path(tmp) / "dump"
            _decrypt_to(backup_file, dump)
            _restore_into(dump, url.set(database=scratch))
        test_engine = create_engine(url.set(database=scratch))
        restored = _counts(test_engine)
        test_engine.dispose()
        live = _counts(db.engine)
    finally:
        with admin_engine.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{scratch}"'))
        admin_engine.dispose()
    minutes = (time.time() - started) / 60
    click.echo(f"{'Table':<15}{'Backup':>10}{'Live now':>10}")
    for t in KEY_TABLES:
        click.echo(f"{t:<15}{restored[t]:>10}{live[t]:>10}")
    ok = restored["asset"] > 0 and restored["app_user"] > 0
    summary = f"Restore test {'PASSED' if ok else 'FAILED'} in {minutes:.1f} min from {Path(backup_file).name}"
    with audit.system_actor("restore-test"):
        audit.log("backup.restore_test", summary=summary, context={"backup": restored, "live": live}, commit=True)
    click.echo(summary)
    if not ok:
        raise SystemExit(1)
