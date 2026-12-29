"""FR-01 sign-in security."""
from __future__ import annotations

import re
import time
from datetime import timedelta

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from sqlalchemy import func, select
from werkzeug.security import check_password_hash, generate_password_hash

from ..extensions import db
from ..models import User
from ..models.mixins import utcnow
from ..security import safe_next_url
from ..services import audit
from ..utils import fmt_datetime

bp = Blueprint("auth", __name__)
_DUMMY_HASH = generate_password_hash("timing-equaliser")
GENERIC_FAIL = "Incorrect username or password."


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(safe_next_url(request.args.get("next")) or url_for("main.dashboard"))
    no_users = db.session.execute(select(User.id).limit(1)).first() is None
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()[:64]
        password = request.form.get("password") or ""
        user = db.session.execute(select(User).where(func.lower(User.username) == username.lower())).scalar_one_or_none()
        cfg = current_app.config
        if user is None:
            check_password_hash(_DUMMY_HASH, password)  # same work as a real check
            audit.log("login.failed", summary="Unknown username", context={"attempted": username}, commit=True)
            flash(GENERIC_FAIL, "error")
        elif user.is_locked():
            # Refused even if the password is right (FR-01 AC).
            audit.log("login.refused_locked", entity=user, user=(user.id, user.username), commit=True)
            flash(f"This account is locked after {cfg['LOCKOUT_THRESHOLD']} wrong passwords. "
                  f"Try again after {fmt_datetime(user.locked_until)} or ask the System Admin to unlock it.", "error")
        elif not user.active:
            check_password_hash(_DUMMY_HASH, password)
            audit.log("login.refused_disabled", entity=user, user=(user.id, user.username), commit=True)
            flash(GENERIC_FAIL, "error")
        elif user.check_password(password):
            next_url = safe_next_url(request.form.get("next") or request.args.get("next"))
            user.failed_logins = 0
            user.locked_until = None
            user.last_login_at = utcnow()
            user.last_seen_ip = request.remote_addr
            session.clear()  # new session on sign-in (no fixation)
            login_user(user)
            session["last_seen"] = time.time()
            audit.log("login.success", entity=user)
            db.session.commit()
            if user.must_change_password:
                return redirect(url_for("auth.change_password", next=next_url))
            return redirect(next_url or url_for("main.dashboard"))
        else:
            user.failed_logins += 1
            if user.failed_logins >= cfg["LOCKOUT_THRESHOLD"]:
                user.locked_until = utcnow() + timedelta(minutes=cfg["LOCKOUT_MINUTES"])
                user.failed_logins = 0
                audit.log("login.locked", entity=user, user=(user.id, user.username),
                          summary=f"Locked for {cfg['LOCKOUT_MINUTES']} minutes")
                flash(f"Too many wrong passwords. The account is locked for {cfg['LOCKOUT_MINUTES']} minutes.", "error")
            else:
                flash(GENERIC_FAIL, "error")
            audit.log("login.failed", entity=user, user=(user.id, user.username), summary="Wrong password")
            db.session.commit()
    return render_template("auth/login.html", next=request.args.get("next", ""), no_users=no_users)


@bp.route("/logout", methods=["POST"])
@login_required
def logout():
    audit.log("logout", entity=current_user)
    db.session.commit()
    logout_user()
    session.clear()
    flash("You have signed out.", "info")
    return redirect(url_for("auth.login"))


def password_problems(user: User, new: str, again: str) -> list[str]:
    n = current_app.config["PASSWORD_MIN_LENGTH"]
    problems = []
    if len(new) < n:
        problems.append(f"at least {n} characters")
    if not (re.search(r"[A-Za-z]", new) and re.search(r"\d", new)):
        problems.append("both letters and numbers")
    if user.username.lower() in new.lower():
        problems.append("must not contain the username")
    if new != again:
        problems.append("both entries must match")
    return problems


@bp.route("/password", methods=["GET", "POST"])
@login_required
def change_password():
    next_url = safe_next_url(request.values.get("next"))
    if request.method == "POST":
        user: User = current_user._get_current_object()
        current = request.form.get("current", "")
        new, again = request.form.get("new", ""), request.form.get("again", "")
        if not user.check_password(current):
            flash("Current password is incorrect.", "error")
        elif user.check_password(new):
            flash("The new password must be different from the current one.", "error")
        elif problems := password_problems(user, new, again):
            flash("New password needs: " + "; ".join(problems) + ".", "error")
        else:
            user.set_password(new, temporary=False)
            user.session_version += 1  # ends this user's other open sessions
            audit.log("user.password_changed", entity=user)
            db.session.commit()
            login_user(user)
            session["last_seen"] = time.time()
            flash("Password changed.", "success")
            return redirect(next_url or url_for("main.dashboard"))
    return render_template("auth/change_password.html", next=next_url or "",
                           min_len=current_app.config["PASSWORD_MIN_LENGTH"])
