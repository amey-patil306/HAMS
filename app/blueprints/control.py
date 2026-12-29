"""Phase 3 screens: transfers (FR-09), verification (FR-10), disposal (FR-11),
attachments (FR-08), alerts (FR-19), reports (FR-21), depreciation year close (FR-20)."""
from __future__ import annotations

from flask import (Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, send_file,
                   url_for)
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import (Asset, Attachment, Disposal, DisposalStatus, Transfer, TransferStatus, Verification)
from ..security import P, can, can_see_asset, refuse, require, scope_assets
from ..services import alerts as alert_svc
from ..services import assets as asset_svc
from ..services import attachments as att_svc
from ..services import audit, exports, settings
from ..services import control as svc
from ..services import depreciation as dep
from ..services import masters as master_svc
from ..services import pdf as pdf_svc
from ..services import reports as rep
from ..services.common import RuleError, today
from ._helpers import paginate

bp = Blueprint("control", __name__)


def _asset(asset_id) -> Asset:
    a = db.session.get(Asset, asset_id)
    if a is None:
        abort(404)
    if not can_see_asset(a):
        refuse("asset outside user's scope", asset_id=asset_id)
    return a


def _date(v):
    if not v:
        return None
    try:
        return asset_svc.parse_date(v)
    except ValueError:
        raise RuleError(f"'{v}' is not a date.") from None


# ============================================================================ transfers

@bp.route("/transfers")
@login_required
def transfers():
    if not (can(P.TRANSFER_REQUEST) or can(P.TRANSFER_DECIDE)):
        refuse("transfers")
    visible = scope_assets(select(Asset.id)).scalar_subquery()
    stmt = select(Transfer)
    if current_user.role == "department_incharge":
        ids = current_user.department_ids or {-1}
        stmt = stmt.where(Transfer.to_department_id.in_(ids) | Transfer.from_department_id.in_(ids))
    else:
        stmt = stmt.where(Transfer.asset_id.in_(visible))
    show = request.args.get("show", "pending")
    if show == "pending":
        stmt = stmt.where(Transfer.status == TransferStatus.PENDING.value)
    elif show == "loans":
        stmt = stmt.where(Transfer.is_loan.is_(True), Transfer.status == TransferStatus.ACCEPTED.value)
    page = paginate(stmt.order_by(Transfer.id.desc()))
    return render_template("control/transfers.html", page=page, show=show, can_decide=svc.can_decide, today=today())


@bp.route("/assets/<int:asset_id>/transfer", methods=["POST"])
@login_required
@require(P.TRANSFER_REQUEST)
def transfer_request(asset_id):
    a = _asset(asset_id)
    f = request.form
    try:
        t = svc.request_transfer(a, to_department_id=int(f.get("to_department_id") or 0),
                                 to_location_id=int(f.get("to_location_id") or 0) or None, reason=f.get("reason", ""),
                                 receiver_name=f.get("receiver_name"), is_loan=f.get("is_loan") == "1",
                                 return_due=_date(f.get("return_due")), user_id=current_user.id)
        db.session.commit()
        flash(f"Transfer requested. The asset is In transit until {t.to_department.name} accepts it.", "success")
    except (RuleError, ValueError) as e:
        db.session.rollback()
        flash(f"Not requested: {e}", "error")
    return redirect(url_for("assets.detail", asset_id=asset_id))


@bp.route("/transfers/<int:transfer_id>/<action>", methods=["POST"])
@login_required
def transfer_action(transfer_id, action):
    t = db.session.get(Transfer, transfer_id)
    if t is None:
        abort(404)
    try:
        if action in ("accept", "reject"):
            if not can(P.TRANSFER_DECIDE):
                refuse("transfer decide", transfer_id=transfer_id)
            svc.decide(t, user=current_user, accept=action == "accept", note=request.form.get("note"))
        elif action == "cancel":
            svc.cancel_transfer(t, user=current_user)
        elif action == "return":
            if not (can(P.TRANSFER_DECIDE) or can(P.TRANSFER_REQUEST)):
                refuse("loan return", transfer_id=transfer_id)
            svc.return_loan(t, note=request.form.get("note"))
        else:
            abort(404)
        db.session.commit()
        flash("Transfer updated.", "success")
    except RuleError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(request.referrer or url_for("control.transfers"))


# ============================================================================ verification

@bp.route("/verification", methods=["GET", "POST"])
@login_required
@require(P.VERIFY_RUN)
def verifications():
    if request.method == "POST":
        try:
            dept = int(request.form.get("department_id") or 0) or None
            loc = int(request.form.get("location_id") or 0) or None
            if current_user.role in ("department_incharge", "floor_staff") and dept not in current_user.department_ids:
                raise RuleError("Choose one of your departments.")
            v = svc.start_verification(department_id=dept, location_id=loc if not dept else None, user_id=current_user.id)
            db.session.commit()
            return redirect(url_for("control.verification", ver_id=v.id))
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
    page = paginate(select(Verification).order_by(Verification.id.desc()))
    depts = master_svc.options("department")
    if current_user.role in ("department_incharge", "floor_staff"):
        depts = [d for d in depts if d[0] in current_user.department_ids]
    return render_template("control/verifications.html", page=page, departments=depts,
                           locations=master_svc.options("location"))


@bp.route("/verification/<int:ver_id>", methods=["GET", "POST"])
@login_required
@require(P.VERIFY_RUN)
def verification(ver_id):
    v = db.session.get(Verification, ver_id)
    if v is None:
        abort(404)
    if request.method == "POST":
        try:
            if request.form.get("action") == "signoff":
                if not can(P.VERIFY_SIGNOFF):
                    refuse("verification sign-off", ver_id=ver_id)
                svc.sign_off(v, user=current_user, remarks=request.form.get("remarks"))
                db.session.commit()
                flash("Signed off. The result is now frozen.", "success")
            else:
                a, result = svc.record_scan(v, request.form.get("code", ""), user_id=current_user.id)
                db.session.commit()
                msg = {"found": ("success", f"✓ {a.tag} found"), "elsewhere": ("warning", f"⚠ {a.tag} belongs to "
                       f"{a.department.name if a.department else 'the store'} — recorded as found here"),
                       "already": ("info", f"{a.tag} was already scanned")}[result]
                flash(msg[1], msg[0])
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("control.verification", ver_id=v.id))
    return render_template("control/verification.html", v=v, r=svc.verification_result(v))


# ============================================================================ disposal

@bp.route("/disposals")
@login_required
def disposals():
    if not (can(P.DISPOSAL_REQUEST) or can(P.DISPOSAL_APPROVE) or can(P.REPORTS_VIEW)):
        refuse("disposals")
    visible = scope_assets(select(Asset.id)).scalar_subquery()
    stmt = select(Disposal).where(Disposal.asset_id.in_(visible))
    show = request.args.get("show", "open")
    if show == "open":
        stmt = stmt.where(Disposal.status.in_([DisposalStatus.REQUESTED.value, DisposalStatus.APPROVED.value]))
    page = paginate(stmt.order_by(Disposal.id.desc()))
    return render_template("control/disposals.html", page=page, show=show)


@bp.route("/assets/<int:asset_id>/dispose", methods=["POST"])
@login_required
@require(P.DISPOSAL_REQUEST)
def disposal_request(asset_id):
    a = _asset(asset_id)
    try:
        d = svc.request_disposal(a, reason=request.form.get("reason", ""), assessment=request.form.get("assessment", ""),
                                 user_id=current_user.id)
        db.session.commit()
        flash("Disposal requested. A second person must approve it" + (" (Finance, because of the book value)."
                                                                         if d.finance_required else "."), "success")
        return redirect(url_for("control.disposal", disposal_id=d.id))
    except RuleError as e:
        db.session.rollback()
        flash(f"Not requested: {e}", "error")
        return redirect(url_for("assets.detail", asset_id=asset_id))


@bp.route("/disposals/<int:disposal_id>", methods=["GET", "POST"])
@login_required
def disposal(disposal_id):
    d = db.session.get(Disposal, disposal_id)
    if d is None:
        abort(404)
    if not can_see_asset(d.asset):
        refuse("disposal outside scope", disposal_id=disposal_id)
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action in ("approve", "reject"):
                if not can(P.DISPOSAL_APPROVE):
                    refuse("disposal approve", disposal_id=disposal_id)
                svc.decide_disposal(d, user=current_user, approve=action == "approve", note=request.form.get("note"))
            elif action == "complete":
                if not can(P.DISPOSAL_COMPLETE):
                    refuse("disposal complete", disposal_id=disposal_id)
                svc.complete_disposal(d, user=current_user, method=request.form.get("method", ""),
                                      disposal_date=_date(request.form.get("disposal_date")) or today(),
                                      value_realised=request.form.get("value_realised"), buyer=request.form.get("buyer"),
                                      data_wipe_confirmed=request.form.get("data_wipe") == "1",
                                      data_wipe_note=request.form.get("data_wipe_note"))
            else:
                abort(400)
            db.session.commit()
            flash("Saved.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("control.disposal", disposal_id=d.id))
    return render_template("control/disposal.html", d=d, methods=svc.DISPOSAL_METHODS, today=today(),
                           attachments=att_svc.for_entity("disposal", d.id), limit=svc.finance_limit())


# ============================================================================ attachments

def _can_attach_view(att: Attachment) -> bool:
    if att.entity_type == "contract":
        return can(P.CONTRACT_VIEW)
    if att.entity_type == "incident":
        return can(P.SERVICE_VIEW)
    a = att_svc.owning_asset(att)
    return a is not None and can_see_asset(a)


@bp.route("/attachments/upload", methods=["POST"])
@login_required
@require(P.ATTACH_UPLOAD)
def attachment_upload():
    etype = request.form.get("entity_type", "")
    eid = request.form.get("entity_id", type=int)
    model = att_svc.ENTITY_MODELS.get(etype)
    obj = db.session.get(model, eid) if model and eid else None
    if obj is None:
        abort(404)
    owner = obj if isinstance(obj, Asset) else getattr(obj, "asset", None)
    if owner is not None and not can_see_asset(owner):
        refuse("attachment upload outside scope", entity_type=etype, entity_id=eid)
    try:
        att = att_svc.save(request.files.get("file"), entity_type=etype, entity_id=eid, kind=request.form.get("kind", ""),
                           user_id=current_user.id, replaces_id=request.form.get("replaces_id", type=int))
        db.session.commit()
        flash(f"{att.filename} uploaded" + (f" (version {att.version})" if att.version > 1 else "") + ".", "success")
    except RuleError as e:
        db.session.rollback()
        flash(f"Not uploaded: {e}", "error")
    return redirect(request.referrer or url_for("main.dashboard"))


@bp.route("/attachments/<int:att_id>")
@login_required
def attachment(att_id):
    att = db.session.get(Attachment, att_id)
    if att is None:
        abort(404)
    if not _can_attach_view(att):
        refuse("attachment outside scope", attachment_id=att_id)
    audit.log("attachment.download", entity=att, summary=att.filename)
    db.session.commit()
    return send_file(att_svc.file_path(att), mimetype=att.mime, download_name=att.filename,
                     as_attachment=att.mime == "application/pdf" and request.args.get("dl") == "1")


# ============================================================================ alerts

@bp.route("/alerts", methods=["GET", "POST"])
@login_required
@require(P.ALERTS_VIEW)
def alerts():
    if request.method == "POST":
        for key in request.form.getlist("key"):
            alert_svc.acknowledge(current_user.id, key)
        audit.log("alert.acknowledged", summary=f"{len(request.form.getlist('key'))} alert(s)")
        db.session.commit()
        flash("Acknowledged.", "success")
        return redirect(url_for("control.alerts"))
    items = alert_svc.compute(current_user)
    return render_template("control/alerts.html", alerts=items)


# ============================================================================ reports

def _params() -> rep.Params:
    a = request.args
    p = rep.Params()
    try:
        p.date_from = asset_svc.parse_date(a.get("from")) if a.get("from") else None
        p.date_to = asset_svc.parse_date(a.get("to")) if a.get("to") else None
    except ValueError:
        flash("Dates were not understood and were ignored.", "warning")
    p.department_id = a.get("department", type=int)
    p.fy = a.get("fy", type=int)
    p.tag = a.get("tag", "").strip() or None
    return p


def _filters_text(r: rep.ReportDef, p: rep.Params) -> str:
    parts = []
    if p.date_from or p.date_to:
        parts.append(f"{r.date_label}: {p.date_from:%d-%m-%Y}" if p.date_from else f"{r.date_label}: …")
        parts[-1] += f" to {p.date_to:%d-%m-%Y}" if p.date_to else " onwards"
    if p.department_id:
        d = db.session.get(master_svc.SPECS["department"].model, p.department_id)
        parts.append(f"Department: {d.name if d else p.department_id}")
    if p.tag:
        parts.append(f"Asset: {p.tag}")
    return " · ".join(parts)


@bp.route("/reports")
@login_required
@require(P.REPORTS_VIEW)
def reports_home():
    return render_template("control/reports_home.html", reports=[r for r in rep.REPORTS.values() if can(r.permission)])


@bp.route("/reports/<key>")
@login_required
def report(key):
    r = rep.REPORTS.get(key)
    if r is None:
        abort(404)
    if not can(r.permission):
        refuse("report", report=key)
    p = _params()
    data = r.func(p)
    fmt = request.args.get("format")
    filters = _filters_text(r, p)
    if fmt in ("xlsx", "pdf"):
        audit.log("export", summary=f"Report '{r.title}' ({fmt}), {len(data.rows)} rows", context={"filters": request.args.to_dict()})
        db.session.commit()
        prepared = f"{current_user.full_name} ({current_user.username})"
        if fmt == "xlsx":
            rows = data.rows + ([[]] + [[k, v] for k, v in data.totals] if data.totals else [])
            blob = exports.to_xlsx(r.title, data.columns, rows, hospital=settings.get("hospital_name"),
                                   prepared_by=prepared, filters=filters)
            mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            blob = pdf_svc.build(f"{settings.get('hospital_name')} — {r.title}", data.columns,
                                 [[rep.cell_text(v) for v in row] for row in data.rows], totals=data.totals,
                                 filters=filters, prepared_by=prepared, note=data.note)
            mime = "application/pdf"
        return Response(blob, mimetype=mime, headers={"Content-Disposition": f"attachment; filename={key}-report.{fmt}"})
    fy_now = dep.fy_of(today())
    return render_template("control/report.html", r=r, data=data, p=p, cell=rep.cell_text, filters=filters,
                           departments=master_svc.options("department"),
                           fy_options=[(y, dep.fy_label(y)) for y in range(fy_now, fy_now - 8, -1)],
                           args=request.args, can_close=can(P.DEPRECIATION_MANAGE))


@bp.route("/reports/depreciation/close", methods=["POST"])
@login_required
@require(P.DEPRECIATION_MANAGE)
def close_fy():
    year = request.form.get("fy", type=int)
    try:
        dep.close_year(year, user_id=current_user.id)
        db.session.commit()
        flash(f"{dep.fy_label(year)} closed. Its figures are now frozen.", "success")
    except RuleError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("control.report", key="depreciation", fy=year))
