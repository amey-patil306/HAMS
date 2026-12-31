"""Choithram Hospital Asset Management Portal (HAMS) - application factory."""
from __future__ import annotations

import logging
import os
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, logout_user
from flask_wtf.csrf import CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from .config import get_config  # noqa: E402
from .extensions import csrf, db, login_manager, migrate  # noqa: E402
from flask.sessions import SecureCookieSessionInterface  # noqa: E402


class _NoApiSessionInterface(SecureCookieSessionInterface):
    """The machine API (/api/...) is key-authenticated: never send it a session cookie."""

    def save_session(self, app, session, response):
        from flask import request
        if request.path.startswith("/api/"):
            return None
        return super().save_session(app, session, response)

__version__ = "1.0.0"


def create_app(config_name: str | None = None) -> Flask:
    app = Flask(__name__, instance_path=os.environ.get("HAMS_INSTANCE_DIR") or None)
    app.config.from_object(get_config(config_name))
    Path(app.config["INSTANCE_DIR"]).mkdir(parents=True, exist_ok=True)

    if app.config["PROXY_COUNT"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=app.config["PROXY_COUNT"],
                                x_proto=app.config["PROXY_COUNT"], x_host=app.config["PROXY_COUNT"])

    db.init_app(app)
    migrate.init_app(app, db, directory=str(Path(__file__).resolve().parent.parent / "migrations"),
                     render_as_batch=True, compare_type=True)
    csrf.init_app(app)
    app.session_interface = _NoApiSessionInterface()
    login_manager.init_app(app)

    from . import models  # noqa: F401  (register mappers)
    from .services import audit  # noqa: F401  (register audit listeners)

    _configure_logging(app)
    _register_blueprints(app)
    _register_request_hooks(app)
    _register_errors(app)
    _register_template_helpers(app)

    from .cli import register_cli
    register_cli(app)
    return app


@login_manager.user_loader
def _load_user(token: str):
    """Session token is '<id>:<session_version>'. A disabled user, or one whose password
    was reset, gets None here, so their open session ends on the next click (FR-02)."""
    from .models import User
    try:
        uid, ver = (int(x) for x in token.split(":", 1))
    except (ValueError, AttributeError):
        return None
    user = db.session.get(User, uid)
    if user is None or not user.active or user.session_version != ver:
        return None
    return user


def _register_blueprints(app: Flask) -> None:
    from .blueprints import (admin, assets, audit_log, auth, control, imports, main, masters, privacy,
                            procurement, service, stock, calibration, support, api, telemetry)
    for bp in (auth.bp, main.bp, assets.bp, masters.bp, admin.bp, imports.bp, audit_log.bp, privacy.bp,
               service.bp, control.bp, procurement.bp, stock.bp, calibration.bp, support.bp, api.bp, telemetry.bp):
        app.register_blueprint(bp)


OPEN_ENDPOINTS = {"auth.login", "static", "main.health"}
PASSWORD_CHANGE_ALLOWED = {"auth.change_password", "auth.logout", "static", "main.health"}


def _register_request_hooks(app: Flask) -> None:
    idle = app.config["PERMANENT_SESSION_LIFETIME"].total_seconds()

    @app.before_request
    def _session_rules():
        session.permanent = True
        if request.endpoint in ("static", "main.health") or request.blueprint == "api":
            return None
        now = time.time()
        if current_user.is_authenticated:
            last = session.get("last_seen", now)
            if now - last > idle:
                from .services import audit
                audit.log("logout.idle", summary="Signed out after inactivity", commit=True)
                logout_user()
                session.clear()
                flash("You were signed out after 15 minutes without activity.", "info")
                return redirect(url_for("auth.login", next=request.full_path if request.method == "GET" else None))
            session["last_seen"] = now
            if current_user.must_change_password and request.endpoint not in PASSWORD_CHANGE_ALLOWED:
                flash("Please set a new password before continuing.", "warning")
                return redirect(url_for("auth.change_password", next=request.full_path if request.method == "GET" else None))
        return None

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=()")
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'self'")
        if request.is_secure:
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.blueprint == "api":
            resp.headers.setdefault("Cache-Control", "no-store")
        elif current_user.is_authenticated:
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp


def _register_errors(app: Flask) -> None:
    def render(code, title, message):
        return render_template("errors/error.html", code=code, title=title, message=message), code

    @app.errorhandler(403)
    def forbidden(e):
        return render(403, "Not allowed", "Your role does not allow this page or action. The attempt has been recorded.")

    @app.errorhandler(404)
    def not_found(e):
        return render(404, "Not found", "That page or record does not exist, or you cannot see it.")

    @app.errorhandler(413)
    def too_large(e):
        return render(413, "File too large", "Files can be at most 10 MB.")

    @app.errorhandler(CSRFError)
    def csrf_error(e):
        return render(400, "Form expired", "The form was open too long or was submitted twice. Go back, reload and try again.")

    @app.errorhandler(500)
    def server_error(e):
        db.session.rollback()
        app.logger.exception("Unhandled error on %s", request.path)
        return render(500, "Something went wrong", "The error has been logged for the IT team. Please try again; "
                      "if it keeps happening, use the paper fault form and call IT.")


def _register_template_helpers(app: Flask) -> None:
    from . import utils
    from .models import AssetStatus, Role
    from .security import P, can
    from .services import settings

    app.jinja_env.filters.update(d=utils.fmt_date, dt=utils.fmt_datetime, money=utils.fmt_money, num=utils.fmt_num)
    from .services.attachments import KINDS
    app.jinja_env.globals.update(can=can, P=P, AssetStatus=AssetStatus, Role=Role, app_version=__version__,
                                 att_kinds_all=KINDS, att_labels=KINDS, skill_catalogue=settings.skill_catalogue)

    @app.context_processor
    def _ctx():
        try:
            name = settings.get("hospital_name")
        except Exception:  # database not migrated yet
            db.session.rollback()
            name = "Choithram Hospital & Research Centre"
        return {"hospital_name": name, "today_date": utils.today_local()}


def _configure_logging(app: Flask) -> None:
    if app.testing:
        return
    log_dir = Path(app.config["LOG_DIR"])
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(log_dir / "hams.log", maxBytes=5 * 1024 * 1024, backupCount=10, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.setLevel(logging.INFO)
    app.logger.addHandler(handler)
    app.logger.setLevel(logging.INFO)
