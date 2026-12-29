"""Configuration. Every secret and machine-specific value comes from the environment
(or a .env file next to the project), never from the code."""
from __future__ import annotations

import os
import secrets
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
INST_PATH = Path(os.environ.get("HAMS_INSTANCE_DIR", BASE_DIR / "instance"))


def _bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def _secret_key() -> str:
    """G5: the key must survive restarts. Prefer the environment; otherwise create it
    once in the instance folder and reuse it."""
    key = os.environ.get("HAMS_SECRET_KEY")
    if key:
        return key
    INST_PATH.mkdir(parents=True, exist_ok=True)
    path = INST_PATH / "secret_key"
    if not path.exists():
        path.write_text(secrets.token_hex(32), encoding="ascii")
    return path.read_text(encoding="ascii").strip()


class Config:
    ENV_NAME = "production"
    SECRET_KEY = None  # filled in by create_app
    SQLALCHEMY_DATABASE_URI = os.environ.get(
        "DATABASE_URL", f"sqlite:///{(INST_PATH / 'hams-dev.db').as_posix()}"
    )
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Sessions: HTTPS-only cookie, 15-minute idle logout.
    SESSION_COOKIE_NAME = "hams_session"
    SESSION_COOKIE_SECURE = _bool("HAMS_SECURE_COOKIES", True)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=int(os.environ.get("HAMS_IDLE_MINUTES", "15")))
    SESSION_REFRESH_EACH_REQUEST = True
    REMEMBER_COOKIE_DURATION = timedelta(seconds=0)

    WTF_CSRF_TIME_LIMIT = None  # token lives as long as the session
    MAX_CONTENT_LENGTH = 12 * 1024 * 1024  # uploads up to 10 MB plus form overhead

    # Account protection (FR-01)
    LOCKOUT_THRESHOLD = int(os.environ.get("HAMS_LOCKOUT_THRESHOLD", "5"))
    LOCKOUT_MINUTES = int(os.environ.get("HAMS_LOCKOUT_MINUTES", "15"))
    PASSWORD_MIN_LENGTH = 10

    # Behind the HTTPS reverse proxy (Caddy) there is exactly one proxy hop.
    PROXY_COUNT = int(os.environ.get("HAMS_PROXY_COUNT", "1"))

    TIMEZONE = "Asia/Kolkata"
    PAGE_SIZE = 50
    INSTANCE_DIR = str(INST_PATH)
    LOG_DIR = os.environ.get("HAMS_LOG_DIR", str(INST_PATH / "logs"))

    # Backups (see app/cli.py and docs/OPERATIONS.md)
    BACKUP_DIR = os.environ.get("HAMS_BACKUP_DIR", str(INST_PATH / "backups"))
    BACKUP_MIRROR_DIR = os.environ.get("HAMS_BACKUP_MIRROR_DIR", "")  # second device, e.g. \\NAS\hams
    BACKUP_KEY = os.environ.get("HAMS_BACKUP_KEY", "")
    BACKUP_KEEP_DAYS = int(os.environ.get("HAMS_BACKUP_KEEP_DAYS", "30"))
    PG_BIN_DIR = os.environ.get("HAMS_PG_BIN_DIR", "")


class DevelopmentConfig(Config):
    ENV_NAME = "development"
    SESSION_COOKIE_SECURE = _bool("HAMS_SECURE_COOKIES", False)
    PROXY_COUNT = int(os.environ.get("HAMS_PROXY_COUNT", "0"))
    TEMPLATES_AUTO_RELOAD = True
    SEND_FILE_MAX_AGE_DEFAULT = 0


class TestingConfig(Config):
    ENV_NAME = "testing"
    TESTING = True
    SECRET_KEY = "test-secret"
    SQLALCHEMY_DATABASE_URI = os.environ.get("TEST_DATABASE_URL", "sqlite://")
    SESSION_COOKIE_SECURE = False
    WTF_CSRF_ENABLED = False
    PROXY_COUNT = 0
    PASSWORD_MIN_LENGTH = 10


CONFIGS = {"production": Config, "development": DevelopmentConfig, "testing": TestingConfig}


def get_config(name: str | None):
    cfg = CONFIGS[name or os.environ.get("HAMS_ENV", "production")]
    if cfg.SECRET_KEY is None:
        cfg.SECRET_KEY = _secret_key()
    return cfg
