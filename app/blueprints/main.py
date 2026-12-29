from __future__ import annotations

from datetime import datetime, time, timedelta

from flask import Blueprint, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required
from sqlalchemy import and_, func, select, text

from ..extensions import db
from ..models import Asset, AssetStatus, Category, Department
from ..models.mixins import utcnow
from ..security import P, can, can_see_asset, refuse, require, scope_assets
from ..services import assets as asset_svc
from ..utils import IST, now_local, today_local

bp = Blueprint("main", __name__)


@bp.route("/health")
def health():
    """For monitoring: checks the database answers."""
    try:
        db.session.execute(text("SELECT 1"))
        return jsonify(status="ok")
    except Exception:
        return jsonify(status="database unavailable"), 503


@bp.route("/")
@login_required
@require(P.ASSET_VIEW)
def dashboard():
    base = scope_assets(select(Asset.id))
    scoped_ids = base.subquery()
    in_scope = Asset.id.in_(select(scoped_ids.c.id))

    status_counts = dict(db.session.execute(
        select(Asset.status, func.count()).where(in_scope).group_by(Asset.status)).all())
    statuses = [(s, status_counts.get(s.value, 0)) for s in AssetStatus]
    total = sum(status_counts.values())
    active_total = total - status_counts.get(AssetStatus.DISPOSED.value, 0)

    by_category = db.session.execute(
        select(Category.id, Category.name, func.count(Asset.id))
        .join(Asset, Asset.category_id == Category.id).where(in_scope, Asset.status != AssetStatus.DISPOSED.value)
        .group_by(Category.id, Category.name).order_by(func.count(Asset.id).desc())).all()

    by_department = db.session.execute(
        select(Department.id, Department.name, func.count(Asset.id))
        .join(Asset, Asset.department_id == Department.id).where(in_scope, Asset.status != AssetStatus.DISPOSED.value)
        .group_by(Department.id, Department.name).order_by(func.count(Asset.id).desc()).limit(15)).all()

    today = today_local()
    soon = today + timedelta(days=30)
    active = and_(in_scope, Asset.status.notin_([AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value]))
    warranty_soon = db.session.execute(select(func.count()).where(active, Asset.warranty_end >= today,
                                                                  Asset.warranty_end <= soon)).scalar_one()
    alarms = db.session.execute(
        select(Asset).where(in_scope, Asset.status.in_([AssetStatus.OUT_OF_SERVICE.value, AssetStatus.MISSING.value]))
        .order_by(Asset.status_changed_at.desc()).limit(10)).scalars().all()
    no_department = db.session.execute(select(func.count()).where(active, Asset.department_id.is_(None),
                                                                  Asset.location_id.is_(None))).scalar_one()
    kpi = _service_kpis(in_scope, active, today)
    return render_template("dashboard/index.html", kpi=kpi, statuses=statuses, total=total, active_total=active_total, by_category=by_category,
                           by_department=by_department, warranty_soon=warranty_soon, alarms=alarms,
                           no_department=no_department, today=today, soon=soon, now_hour=now_local().hour)


def _service_kpis(in_scope, active, today) -> dict:
    """FR-22: the numbers a department head or the quality team looks at first."""
    from ..models import Contract, Ticket, WorkOrder
    from ..services import settings
    from ..services.tickets import ACTIVE
    k: dict = {}
    if can(P.SERVICE_VIEW) or can(P.PM_MANAGE):
        month_start = today.replace(day=1)
        wos = db.session.execute(select(WorkOrder).join(Asset, Asset.id == WorkOrder.asset_id)
                                 .where(in_scope, WorkOrder.status != "cancelled", WorkOrder.due_date >= month_start,
                                        WorkOrder.due_date <= today)).scalars().all()
        due = len(wos)
        on_time = sum(1 for w in wos if w.status == "done" and w.done_on_time)
        k["pm_compliance"] = f"{on_time * 100 / due:.0f}%" if due else "—"
        k["pm_due_month"] = due
        k["pm_overdue"] = db.session.execute(select(func.count()).select_from(WorkOrder).join(Asset, Asset.id == WorkOrder.asset_id)
                                             .where(in_scope, WorkOrder.status == "open", WorkOrder.due_date < today)).scalar_one()
        k["cal_overdue"] = db.session.execute(select(func.count()).select_from(WorkOrder).join(Asset, Asset.id == WorkOrder.asset_id)
                                              .where(in_scope, WorkOrder.status == "open", WorkOrder.due_date < today,
                                                     WorkOrder.plan_type == "calibration")).scalar_one()
        k["open_tickets"] = db.session.execute(select(func.count()).select_from(Ticket).join(Asset, Asset.id == Ticket.asset_id)
                                               .where(in_scope, Ticket.status.in_(ACTIVE))).scalar_one()
        since = datetime.combine(today - timedelta(days=30), time.min, tzinfo=IST)
        recent = db.session.execute(select(Ticket).join(Asset, Asset.id == Ticket.asset_id)
                                    .where(in_scope, (Ticket.opened_at >= since) | Ticket.status.in_(ACTIVE))).scalars().all()
        down_min = 0
        now = utcnow()
        for t in recent:
            start = max(t.opened_at, since)
            end = t.resolved_at or now
            down_min += max(0, int((end - start).total_seconds() // 60))
        crit = db.session.execute(select(func.count()).where(active, Asset.criticality == "High")).scalar_one()
        k["downtime_hours"] = round(down_min / 60, 1)
        rep = [t.repair_minutes for t in recent if t.repair_minutes is not None]
        k["mttr"] = f"{sum(rep) / len(rep) / 60:.1f} h" if rep else "—"
        total_active = db.session.execute(select(func.count()).where(active)).scalar_one()
        k["uptime"] = f"{100 - (down_min * 100 / (total_active * 30 * 24 * 60)):.2f}%" if total_active else "—"
        k["critical_assets"] = crit
    if can(P.CONTRACT_VIEW):
        k["contracts_expiring"] = db.session.execute(select(func.count()).select_from(Contract).where(
            Contract.active.is_(True), Contract.end_date >= today, Contract.end_date <= today + timedelta(days=90))).scalar_one()
    try:
        days = int(settings.get("not_seen_days") or 180)
    except ValueError:
        days = 180
    cutoff = datetime.combine(today - timedelta(days=days), time.min, tzinfo=IST)
    k["not_seen"] = db.session.execute(select(func.count()).where(
        active, Asset.status != AssetStatus.MISSING.value,
        func.coalesce(Asset.last_seen_at, Asset.created_at) < cutoff)).scalar_one()
    k["not_seen_days"] = days
    return k


@bp.route("/scan")
@login_required
@require(P.ASSET_VIEW)
def scan():
    """QR labels point here: /scan?q=<tag>. After sign-in the user lands back here (G7)."""
    q = (request.args.get("q") or "").strip()
    if not q:
        return render_template("assets/scan.html", q="")
    asset = asset_svc.find_by_code(q)
    if asset is None:
        flash(f"No asset found for '{q}'.", "error")
        return render_template("assets/scan.html", q=q)
    if not can_see_asset(asset):
        refuse("asset outside user's scope (scan)", asset_id=asset.id)
    return redirect(url_for("assets.detail", asset_id=asset.id, scanned=1))
