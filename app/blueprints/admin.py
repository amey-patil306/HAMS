"""FR-02 user lifecycle, settings and backup status (System Admin)."""
from __future__ import annotations

import secrets
import string
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import Department, Role, User
from ..security import P, SCOPE_DEPARTMENT, or_search, require
from ..services import audit, settings
from ._helpers import paginate

bp = Blueprint("admin", __name__, url_prefix="/admin")
USERNAME_OK = set(string.ascii_letters + string.digits + "._-")


def temp_password() -> str:
    """Readable one-time password: no 0/O or 1/l confusion."""
    alphabet = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(12))
        if any(c.isdigit() for c in pw) and any(c.isalpha() for c in pw):
            return pw


def active_admin_count(exclude_id: int | None = None) -> int:
    stmt = select(func.count()).select_from(User).where(User.role == Role.ADMIN.value, User.active.is_(True))
    if exclude_id:
        stmt = stmt.where(User.id != exclude_id)
    return db.session.execute(stmt).scalar_one()


@bp.route("/users")
@login_required
@require(P.USERS_MANAGE)
def users():
    stmt = select(User)
    q = request.args.get("q", "").strip()
    if q:
        stmt = stmt.where(or_search([User.username, User.full_name, User.email], q))
    if request.args.get("role") in {r.value for r in Role}:
        stmt = stmt.where(User.role == request.args["role"])
    show = request.args.get("show", "active")
    if show == "active":
        stmt = stmt.where(User.active.is_(True))
    elif show == "disabled":
        stmt = stmt.where(User.active.is_(False))
    page = paginate(stmt.order_by(func.lower(User.username)))
    return render_template("admin/users.html", page=page, roles=list(Role), q=q, show=show,
                           role=request.args.get("role", ""))


def _user_form(user: User | None) -> tuple[dict, dict]:
    f = request.form
    values = {"username": f.get("username", "").strip(), "full_name": " ".join(f.get("full_name", "").split()),
              "email": f.get("email", "").strip() or None, "phone": f.get("phone", "").strip() or None,
              "role": f.get("role", ""), "department_ids": [int(x) for x in f.getlist("department_ids") if x.isdigit()],
              "skills": [x for x in f.getlist("skills") if x in set(settings.skill_catalogue())]}
    errors = {}
    if user is None:
        u = values["username"]
        if not (3 <= len(u) <= 64) or not set(u) <= USERNAME_OK:
            errors["username"] = "3-64 characters: letters, numbers, . _ -"
        elif db.session.execute(select(User.id).where(func.lower(User.username) == u.lower())).first():
            errors["username"] = "already taken (usernames are never reused)"
    if len(values["full_name"]) < 2:
        errors["full_name"] = "required"
    if values["role"] not in {r.value for r in Role}:
        errors["role"] = "choose a role"
    elif Role(values["role"]) in SCOPE_DEPARTMENT and not values["department_ids"]:
        errors["department_ids"] = "In-charge and Floor Staff need at least one department"
    if values["email"] and "@" not in values["email"]:
        errors["email"] = "not a valid email"
    if user is not None and user.id == current_user.id and values["role"] != user.role:
        errors["role"] = "you cannot change your own role"
    if user is not None and user.role == Role.ADMIN.value and values["role"] != Role.ADMIN.value \
            and user.active and active_admin_count(exclude_id=user.id) == 0:
        errors["role"] = "this is the last active System Admin"
    return values, errors


def _apply(user: User, values: dict):
    for k in ("full_name", "email", "phone", "role", "skills"):
        setattr(user, k, values[k])
    depts = db.session.execute(select(Department).where(Department.id.in_(values["department_ids"]))).scalars().all()
    user.departments = list(depts)


@bp.route("/users/new", methods=["GET", "POST"])
@bp.route("/users/<int:user_id>/edit", methods=["GET", "POST"])
@login_required
@require(P.USERS_MANAGE)
def user_edit(user_id=None):
    user = db.session.get(User, user_id) if user_id else None
    if user_id and user is None:
        abort(404)
    values, errors = {}, {}
    if request.method == "POST":
        values, errors = _user_form(user)
        if not errors:
            pw = None
            if user is None:
                pw = temp_password()
                user = User(username=values["username"])
                user.set_password(pw, temporary=True)
                db.session.add(user)
            _apply(user, values)
            try:
                db.session.flush()
                audit.log("user.created" if pw else "user.updated", entity=user)
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                errors["username"] = "already taken"
            else:
                if pw:
                    flash(f"User {user.username} created. One-time password: {pw} — give it to the person; "
                          "they must change it at first sign-in. It is not shown again.", "password")
                else:
                    flash("User saved.", "success")
                return redirect(url_for("admin.users"))
    depts = db.session.execute(select(Department).where(Department.active.is_(True)).order_by(func.lower(Department.name))).scalars().all()
    return render_template("admin/user_form.html", user=user, values=values, errors=errors, roles=list(Role),
                           departments=depts, dept_roles=[r.value for r in SCOPE_DEPARTMENT])


@bp.route("/users/<int:user_id>/<action>", methods=["POST"])
@login_required
@require(P.USERS_MANAGE)
def user_action(user_id, action):
    user = db.session.get(User, user_id)
    if user is None:
        abort(404)
    if action == "disable":
        if user.id == current_user.id:
            flash("You cannot disable your own account.", "error")
        elif user.role == Role.ADMIN.value and active_admin_count(exclude_id=user.id) == 0:
            flash("This is the last active System Admin and cannot be disabled.", "error")
        else:
            user.active = False
            user.session_version += 1  # their open session ends on the next click
            audit.log("user.disabled", entity=user)
            db.session.commit()
            flash(f"{user.username} disabled. History keeps their name.", "success")
    elif action == "enable":
        user.active = True
        audit.log("user.enabled", entity=user)
        db.session.commit()
        flash(f"{user.username} enabled.", "success")
    elif action == "reset":
        pw = temp_password()
        user.set_password(pw, temporary=True)
        user.session_version += 1
        user.locked_until, user.failed_logins = None, 0
        audit.log("user.password_reset", entity=user)
        db.session.commit()
        flash(f"New one-time password for {user.username}: {pw} — it must be changed at next sign-in. "
              "It is not shown again.", "password")
    elif action == "unlock":
        user.locked_until, user.failed_logins = None, 0
        audit.log("user.unlocked", entity=user)
        db.session.commit()
        flash(f"{user.username} unlocked.", "success")
    else:
        abort(404)
    return redirect(request.referrer or url_for("admin.users"))


@bp.route("/settings", methods=["GET", "POST"])
@login_required
@require(P.SETTINGS_MANAGE)
def settings_page():
    if request.method == "POST":
        values = {d.key: request.form.get(d.key, "") for d in settings.DEFINITIONS}
        url = values.get("portal_base_url", "").strip()
        if url and not url.startswith(("http://", "https://")):
            flash("Portal address must start with https:// (or http:// for testing).", "error")
        else:
            settings.set_many(values)
            db.session.commit()
            flash("Settings saved.", "success")
            return redirect(url_for("admin.settings_page"))
    return render_template("admin/settings.html", defs=settings.DEFINITIONS, values=settings.all_values())


@bp.route("/backups")
@login_required
@require(P.SETTINGS_MANAGE)
def backups():
    cfg = current_app.config
    files = []
    for folder in filter(None, [cfg["BACKUP_DIR"], cfg["BACKUP_MIRROR_DIR"]]):
        p = Path(folder)
        try:
            for f in sorted(p.glob("hams-*.enc"), reverse=True)[:40]:
                st = f.stat()
                files.append({"folder": folder, "name": f.name, "size": st.st_size,
                              "at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)})
        except OSError as e:
            flash(f"Cannot read {folder}: {e}", "error")
    return render_template("admin/backups.html", files=files, cfg=cfg, key_set=bool(cfg["BACKUP_KEY"]))
