"""FR-24 audit trail.

Every create / update / delete of a model marked ``__audit__ = True`` is captured
automatically in the same transaction, with old and new values per field, the person,
the time and the device (IP) address. Business events (sign-in, export, label print,
refusals...) are written with :func:`log`.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from flask import has_request_context, request
from flask_login import current_user
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from ..extensions import db
from ..models.mixins import utcnow
from ..models.system import AuditEntry

_extra_context: contextvars.ContextVar[dict | None] = contextvars.ContextVar("audit_ctx", default=None)
_system_actor: contextvars.ContextVar[str | None] = contextvars.ContextVar("audit_actor", default=None)
ALWAYS_EXCLUDE = {"updated_at", "created_at"}


@contextmanager
def audit_context(**values):
    """Attach extra context (e.g. import_batch=12) to every entry written inside the block."""
    merged = {**(_extra_context.get() or {}), **values}
    token = _extra_context.set(merged)
    try:
        yield
    finally:
        _extra_context.reset(token)


@contextmanager
def system_actor(name: str):
    """For CLI jobs and scripts with no signed-in user."""
    token = _system_actor.set(name)
    try:
        yield
    finally:
        _system_actor.reset(token)


def _jsonable(v: Any):
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, (list, tuple, set)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    return str(v)


def actor() -> tuple[int | None, str | None, str | None]:
    """(user_id, username, ip) of whoever is acting now."""
    ip = None
    if has_request_context():
        ip = request.remote_addr
        try:
            if current_user and current_user.is_authenticated:
                return current_user.id, current_user.username, ip
        except Exception:  # pragma: no cover - user loader failure during teardown
            pass
    sys_name = _system_actor.get()
    return None, sys_name, ip


def _context() -> dict | None:
    ctx = dict(_extra_context.get() or {})
    if has_request_context():
        ctx.setdefault("path", request.path)
        ctx.setdefault("method", request.method)
    return ctx or None


def _entry_row(action, entity_type=None, entity_id=None, entity_label=None, summary=None, changes=None,
               context=None, user=None):
    uid, uname, ip = actor()
    if user is not None:  # explicit (e.g. failed login for a known account)
        uid, uname = user
    ctx = _context()
    if context:
        ctx = {**(ctx or {}), **_jsonable(context)}
    return dict(at=utcnow(), user_id=uid, username=uname, ip=ip, action=action,
                entity_type=entity_type, entity_id=None if entity_id is None else str(entity_id),
                entity_label=(entity_label or None) and str(entity_label)[:200],
                summary=summary, changes=_jsonable(changes) if changes else None, context=ctx)


def log(action: str, *, entity=None, entity_type=None, entity_id=None, summary=None, changes=None,
        context=None, user=None, commit: bool = False) -> None:
    """Record a business event. Joins the current transaction unless commit=True."""
    if entity is not None:
        entity_type = entity_type or entity.__tablename__
        entity_id = entity_id if entity_id is not None else inspect(entity).identity and inspect(entity).identity[0]
        label_attr = getattr(entity, "__audit_label__", None)
        label = getattr(entity, label_attr, None) if label_attr else None
    else:
        label = None
    db.session.add(AuditEntry(**_entry_row(action, entity_type, entity_id, label, summary, changes, context, user)))
    if commit:
        db.session.commit()


# --------------------------------------------------------------------------- automatic capture

def _audited(obj) -> bool:
    return getattr(type(obj), "__audit__", False)


def _excluded(obj) -> set[str]:
    return ALWAYS_EXCLUDE | set(getattr(type(obj), "__audit_exclude__", set()))


def _column_changes(obj) -> dict:
    state = inspect(obj)
    excluded = _excluded(obj)
    out = {}
    for attr in state.mapper.column_attrs:
        key = attr.key
        if key in excluded:
            continue
        hist = state.attrs[key].history
        if hist.has_changes():
            old = hist.deleted[0] if hist.deleted else None
            new = hist.added[0] if hist.added else None
            if _jsonable(old) != _jsonable(new):
                out[key] = [_jsonable(old), _jsonable(new)]
    for rel in state.mapper.relationships:
        if rel.secondary is None or rel.key in excluded:
            continue
        hist = state.attrs[rel.key].history
        if hist.has_changes():
            before = sorted({str(x) for x in (hist.unchanged or ())} | {str(x) for x in (hist.deleted or ())})
            after = sorted({str(x) for x in (hist.unchanged or ())} | {str(x) for x in (hist.added or ())})
            if before != after:
                out[rel.key] = [before, after]
    return out


def _snapshot(obj) -> dict:
    state = inspect(obj)
    excluded = _excluded(obj)
    out = {}
    for attr in state.mapper.column_attrs:
        if attr.key in excluded:
            continue
        val = getattr(obj, attr.key)
        if val is not None and val != "":
            out[attr.key] = [None, _jsonable(val)]
    return out


def _label(obj):
    attr = getattr(type(obj), "__audit_label__", None)
    return getattr(obj, attr, None) if attr else None


def _pk(obj):
    ident = inspect(obj).identity
    return ident[0] if ident and len(ident) == 1 else (ident and "-".join(map(str, ident)))


@event.listens_for(Session, "before_flush")
def _before_flush(session, flush_context, instances):
    pending = session.info.setdefault("audit_pending", [])
    for obj in session.new:
        if _audited(obj):
            pending.append(("create", obj, None))
    for obj in session.dirty:
        if _audited(obj) and session.is_modified(obj):
            changes = _column_changes(obj)
            if changes:
                pending.append(("update", obj, changes))
    for obj in session.deleted:
        if _audited(obj):
            snap = _snapshot(obj)
            pending.append(("delete", obj, {k: [v[1], None] for k, v in snap.items()}))


@event.listens_for(Session, "after_flush")
def _after_flush(session, flush_context):
    pending = session.info.pop("audit_pending", None)
    if not pending:
        return
    rows = []
    for action, obj, changes in pending:
        if action == "create":
            changes = _snapshot(obj)
        rows.append(_entry_row(action, obj.__tablename__, _pk(obj), _label(obj), None, changes))
    session.connection().execute(AuditEntry.__table__.insert(), rows)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session):
    session.info.pop("audit_pending", None)
