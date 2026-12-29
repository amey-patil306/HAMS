"""FR-24 audit trail viewer. Read-only: there is no route that edits or deletes entries."""
from __future__ import annotations

from datetime import datetime, time, timedelta

from flask import Blueprint, Response, abort, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import AuditEntry
from ..security import P, or_search, require
from ..services import audit, exports, settings
from ..services.assets import parse_date
from ..utils import IST
from ._helpers import paginate

bp = Blueprint("audit_log", __name__, url_prefix="/audit")


def _query():
    stmt = select(AuditEntry)
    a = request.args
    if q := a.get("q", "").strip():
        stmt = stmt.where(or_search([AuditEntry.username, AuditEntry.entity_label, AuditEntry.summary,
                                     AuditEntry.ip], q))
    if a.get("action"):
        stmt = stmt.where(AuditEntry.action.like(a["action"].strip() + "%"))
    if a.get("entity_type"):
        stmt = stmt.where(AuditEntry.entity_type == a["entity_type"])
    if a.get("entity_id"):
        stmt = stmt.where(AuditEntry.entity_id == a["entity_id"])
    for key, op in (("from", "ge"), ("to", "lt")):
        if a.get(key):
            try:
                d = parse_date(a[key])
            except ValueError:
                continue
            start = datetime.combine(d + (timedelta(days=1) if op == "lt" else timedelta()), time.min, tzinfo=IST)
            stmt = stmt.where(AuditEntry.at >= start if op == "ge" else AuditEntry.at < start)
    return stmt.order_by(AuditEntry.id.desc())


@bp.route("/")
@login_required
@require(P.AUDIT_VIEW)
def index():
    page = paginate(_query())
    return render_template("audit/index.html", page=page, args=request.args)


@bp.route("/export.<fmt>")
@login_required
@require(P.AUDIT_VIEW)
def export(fmt):
    if fmt not in ("xlsx", "csv"):
        abort(404)
    rows = []
    for e in db.session.execute(_query().limit(50000)).scalars():
        changes = "; ".join(f"{k}: {v[0]!s} → {v[1]!s}" for k, v in (e.changes or {}).items())
        rows.append([e.id, e.at, e.username, e.ip, e.action, e.entity_type, e.entity_id, e.entity_label,
                     e.summary, changes])
    headers = ["#", "Time (IST)", "User", "Device address", "Action", "Record type", "Record id", "Record",
               "Summary", "Changes (old → new)"]
    audit.log("export", entity_type="audit_entry", summary=f"Audit log ({fmt}), {len(rows)} rows",
              context={"filters": request.args.to_dict()})
    db.session.commit()
    if fmt == "xlsx":
        data = exports.to_xlsx("Audit log", headers, rows, hospital=settings.get("hospital_name"),
                               prepared_by=f"{current_user.full_name} ({current_user.username})")
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        data, mime = exports.to_csv(headers, rows), "text/csv"
    return Response(data, mimetype=mime, headers={"Content-Disposition": f"attachment; filename=audit-log.{fmt}"})
