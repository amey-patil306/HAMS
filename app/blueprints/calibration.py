"""EAMS FRS FR-5.1 / FR-5.2: calibration register, QA holds and out-of-tolerance investigations."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import OOT_DECISIONS, Asset, AssetStatus, Incident, OotImpact, OotInvestigation
from ..security import P, can, can_see_asset, refuse, require, scope_assets
from ..services import calibration as cal
from ..services import pm as pm_svc
from ..services.common import RuleError
from ._helpers import paginate

bp = Blueprint("calibration", __name__, url_prefix="/calibration")


def _visible():
    return scope_assets(select(Asset.id)).scalar_subquery()


@bp.route("/")
@login_required
@require(P.SERVICE_VIEW)
def register():
    pm_svc.maybe_generate()
    rows = cal.register(asset_filter=_visible())
    kpi = {"overdue_pct": cal.overdue_percent(rows), "total": len(rows),
           "overdue": sum(r["state"] == "overdue" for r in rows),
           "critical_overdue": sum(r["state"] == "overdue" and r["safety_critical"] for r in rows)}
    show = request.args.get("show", "all")
    if show in cal.STATE_LABELS:
        rows = [r for r in rows if r["state"] == show]
    elif show == "critical":
        rows = [r for r in rows if r["safety_critical"]]
    holds = db.session.execute(select(Asset).where(Asset.status == AssetStatus.ON_HOLD.value, Asset.id.in_(_visible()))
                               .order_by(Asset.tag)).scalars().all()
    open_oot = db.session.execute(select(OotInvestigation).where(OotInvestigation.status == "open",
                                                                 OotInvestigation.asset_id.in_(_visible()))
                                  .order_by(OotInvestigation.detected_on)).scalars().all()
    return render_template("calibration/register.html", rows=rows, kpi=kpi, show=show, states=cal.STATE_LABELS,
                           holds=holds, open_oot=open_oot, overdue=cal.overdue,
                           standards=cal.reference_candidates())


@bp.route("/oot")
@login_required
@require(P.SERVICE_VIEW)
def oot_list():
    show = request.args.get("show", "open")
    stmt = select(OotInvestigation).where(OotInvestigation.asset_id.in_(_visible()))
    if show in ("open", "closed"):
        stmt = stmt.where(OotInvestigation.status == show)
    page = paginate(stmt.order_by(OotInvestigation.id.desc()))
    return render_template("calibration/oot_list.html", page=page, show=show)


@bp.route("/oot/<int:oot_id>", methods=["GET", "POST"])
@login_required
@require(P.SERVICE_VIEW)
def oot(oot_id):
    inv = db.session.get(OotInvestigation, oot_id)
    if inv is None:
        abort(404)
    if not can_see_asset(inv.asset):
        refuse("oot outside scope", oot_id=oot_id)
    if request.method == "POST":
        if not can(P.QA_HOLD):
            refuse("oot action", oot_id=oot_id)
        f = request.form
        action = f.get("action")
        try:
            if action == "decide":
                imp = db.session.get(OotImpact, int(f.get("impact_id") or 0))
                if imp is None or imp.investigation_id != inv.id:
                    abort(404)
                cal.decide(imp, user=current_user, decision=f.get("decision", ""), note=f.get("note", ""))
            elif action == "add":
                cal.add_impact(inv, user=current_user, kind=f.get("kind", ""), reference=f.get("reference", ""),
                               description=f.get("description", ""))
            elif action == "close":
                cal.close(inv, user=current_user, conclusion=f.get("conclusion", ""), incident_id=f.get("incident_id"))
            else:
                abort(400)
            db.session.commit()
            flash("Investigation updated.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("calibration.oot", oot_id=inv.id))
    incidents = db.session.execute(select(Incident).order_by(Incident.id.desc()).limit(100)).scalars().all()
    return render_template("calibration/oot.html", inv=inv, decisions=OOT_DECISIONS, incidents=incidents,
                           kinds={k: v for k, v in cal.IMPACT_KINDS.items() if k in ("procedure", "batch", "other")})
