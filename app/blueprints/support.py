"""EAMS FRS FR-3.2 calibration / repair swaps and FR-5.3 warranty / AMC claims with vendor scorecards."""
from __future__ import annotations

from datetime import datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import CLAIM_STATUSES, SWAP_REASONS, Asset, Contract, ServiceClaim, Swap, Ticket
from ..security import P, can, can_see_asset, refuse, require, scope_assets
from ..services import assets as asset_svc
from ..services import claims as claim_svc
from ..services import masters as master_svc
from ..services import swaps as swap_svc
from ..services.common import RuleError, today
from ..utils import IST
from ._helpers import paginate

bp = Blueprint("support", __name__)


def _asset(asset_id) -> Asset:
    a = db.session.get(Asset, asset_id)
    if a is None:
        abort(404)
    if not can_see_asset(a):
        refuse("asset outside scope", asset_id=asset_id)
    return a


def _visible():
    return scope_assets(select(Asset.id)).scalar_subquery()


def _dt(raw) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).replace(tzinfo=IST)
    except ValueError:
        raise RuleError(f"'{raw}' is not a date and time.") from None


# ----------------------------------------------------------------------------- swaps (FR-3.2)

@bp.route("/swaps")
@login_required
@require(P.SERVICE_VIEW)
def swaps():
    show = request.args.get("show", "active")
    stmt = select(Swap).where(Swap.primary_id.in_(_visible()))
    if show == "active":
        stmt = stmt.where(Swap.status == "active")
    elif show == "overdue":
        stmt = stmt.where(Swap.status == "active", Swap.due_back < today())
    page = paginate(stmt.order_by(Swap.status, Swap.due_back))
    return render_template("support/swaps.html", page=page, show=show, today=today())


@bp.route("/assets/<int:asset_id>/swap", methods=["GET", "POST"])
@login_required
@require(P.SWAP_MANAGE)
def swap_new(asset_id):
    primary = _asset(asset_id)
    if request.method == "POST":
        f = request.form
        try:
            standin = _asset(int(f.get("standin_id") or 0)) if (f.get("standin_id") or "").isdigit() else None
            if standin is None:
                raise RuleError("Choose the stand-in unit.")
            from .service import _date
            sw = swap_svc.start(primary, standin, reason=f.get("reason", ""), due_back=_date(f.get("due_back")),
                                user_id=current_user.id, note=f.get("note", ""),
                                send_to_location_id=int(f["send_to_location_id"]) if f.get("send_to_location_id", "").isdigit() else None,
                                ticket_id=int(f["ticket_id"]) if f.get("ticket_id", "").isdigit() else None)
            db.session.commit()
            flash(f"{sw.number}: {standin.tag} now stands in for {primary.tag}.", "success")
            return redirect(url_for("support.swaps"))
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
    tickets = db.session.execute(select(Ticket).where(Ticket.asset_id == primary.id, Ticket.status.notin_(["closed"]))
                                 .order_by(Ticket.id.desc())).scalars().all()
    return render_template("support/swap_form.html", primary=primary, reasons=SWAP_REASONS,
                           candidates=swap_svc.standin_candidates(primary), locations=master_svc.options("location"),
                           tickets=tickets, active=swap_svc.active_for(primary), today=today())


@bp.route("/swaps/<int:swap_id>/restore", methods=["POST"])
@login_required
@require(P.SWAP_MANAGE)
def swap_restore(swap_id):
    sw = db.session.get(Swap, swap_id)
    if sw is None:
        abort(404)
    if not can_see_asset(sw.primary):
        refuse("swap outside scope", swap_id=swap_id)
    try:
        swap_svc.restore(sw, user_id=current_user.id, note=request.form.get("note", ""))
        db.session.commit()
        flash(f"{sw.number}: {sw.primary.tag} and {sw.standin.tag} are back in their places.", "success")
    except RuleError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(request.form.get("next") or url_for("support.swaps"))


# ----------------------------------------------------------------------------- claims (FR-5.3)

@bp.route("/claims")
@login_required
@require(P.CONTRACT_VIEW)
def claims():
    show = request.args.get("show", "open")
    stmt = select(ServiceClaim).where(ServiceClaim.asset_id.in_(_visible()))
    if show == "open":
        stmt = stmt.where(ServiceClaim.status.in_(["open", "attended"]))
    elif show in CLAIM_STATUSES:
        stmt = stmt.where(ServiceClaim.status == show)
    page = paginate(stmt.order_by(ServiceClaim.id.desc()))
    return render_template("support/claims.html", page=page, show=show, statuses=CLAIM_STATUSES)


@bp.route("/assets/<int:asset_id>/claim", methods=["GET", "POST"])
@login_required
@require(P.CLAIM_MANAGE)
def claim_new(asset_id):
    a = _asset(asset_id)
    cover = claim_svc.coverage(a)
    if request.method == "POST":
        f = request.form
        basis, _, contract_id = f.get("cover", "").partition(":")
        try:
            c = claim_svc.log(a, basis=basis, contract_id=contract_id or None, description=f.get("description", ""),
                              user_id=current_user.id, ticket_id=f.get("ticket_id") or None,
                              vendor_reference=f.get("vendor_reference"), amount_claimed=f.get("amount_claimed"))
            db.session.commit()
            flash(f"Claim {c.number} logged with {c.supplier.name}.", "success")
            return redirect(url_for("support.claim", claim_id=c.id))
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
    tickets = db.session.execute(select(Ticket).where(Ticket.asset_id == a.id).order_by(Ticket.id.desc()).limit(30)).scalars().all()
    return render_template("support/claim_form.html", asset=a, cover=cover, tickets=tickets,
                           ticket_id=request.args.get("ticket_id", ""))


@bp.route("/claims/<int:claim_id>", methods=["GET", "POST"])
@login_required
@require(P.CONTRACT_VIEW)
def claim(claim_id):
    c = db.session.get(ServiceClaim, claim_id)
    if c is None:
        abort(404)
    if not can_see_asset(c.asset):
        refuse("claim outside scope", claim_id=claim_id)
    if request.method == "POST":
        if not can(P.CLAIM_MANAGE):
            refuse("claim action", claim_id=claim_id)
        f, action = request.form, request.form.get("action")
        try:
            if action == "attend":
                claim_svc.attend(c, at=_dt(f.get("at")), vendor_reference=f.get("vendor_reference"))
            elif action == "resolve":
                claim_svc.resolve(c, recovered=f.get("recovered"), note=f.get("note", ""), at=_dt(f.get("at")))
            elif action == "reject":
                claim_svc.reject(c, note=f.get("note", ""))
            elif action == "close":
                claim_svc.close(c)
            else:
                abort(400)
            db.session.commit()
            flash("Claim updated.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("support.claim", claim_id=c.id))
    return render_template("support/claim.html", c=c)


@bp.route("/vendors/scorecard")
@login_required
@require(P.CONTRACT_VIEW)
def scorecard():
    return render_template("support/scorecard.html", rows=claim_svc.scorecard())
