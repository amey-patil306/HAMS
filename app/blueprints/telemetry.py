"""EAMS FRS FR-4.6 / 4.7: threshold rules, gateway API keys, open breaches, asset telemetry history."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import ApiKey, Asset, AssetModel, Priority, TelemetryRule
from ..security import P, can, can_see_asset, refuse, require, scope_assets
from ..services import telemetry as svc
from ..services.common import RuleError

bp = Blueprint("telemetry", __name__, url_prefix="/telemetry")


@bp.route("/", methods=["GET"])
@login_required
@require(P.SERVICE_VIEW)
def index():
    visible = set(db.session.execute(scope_assets(select(Asset.id))).scalars())
    rules = db.session.execute(select(TelemetryRule).order_by(TelemetryRule.active.desc(), TelemetryRule.name)).scalars().all()
    keys = db.session.execute(select(ApiKey).order_by(ApiKey.active.desc(), ApiKey.id.desc())).scalars().all() \
        if can(P.API_KEYS) else []
    return render_template("telemetry/index.html", breaches=svc.open_breaches(visible), rules=rules, keys=keys,
                           actions=svc.RULE_ACTIONS)


@bp.route("/rules/new", methods=["GET", "POST"])
@bp.route("/rules/<int:rule_id>", methods=["GET", "POST"])
@login_required
@require(P.TELEMETRY_RULES)
def rule(rule_id=None):
    r = db.session.get(TelemetryRule, rule_id) if rule_id else None
    if rule_id and r is None:
        abort(404)
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        data = dict(request.form)
        tag = (data.pop("asset_tag", "") or "").strip()
        if tag:
            a = db.session.execute(select(Asset).where(Asset.tag == tag)).scalars().first()
            if a is None or not can_see_asset(a):
                flash(f"No asset {tag} that you can see.", "error")
                return render_template("telemetry/rule.html", r=r, form=form, models=_models(), actions=svc.RULE_ACTIONS,
                                       priorities=[p.value for p in Priority])
            data["asset_id"], data["model_id"] = str(a.id), ""
        data["active"] = "1" if request.form.get("active") == "1" else "0"
        try:
            r = svc.save_rule(r, data)
            db.session.commit()
            flash("Rule saved.", "success")
            return redirect(url_for("telemetry.index"))
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
    return render_template("telemetry/rule.html", r=r, form=form, models=_models(), actions=svc.RULE_ACTIONS,
                           priorities=[p.value for p in Priority])


def _models():
    return db.session.execute(select(AssetModel).where(AssetModel.active.is_(True)).order_by(AssetModel.name)).scalars().all()


@bp.route("/keys", methods=["POST"])
@login_required
@require(P.API_KEYS)
def key_new():
    try:
        k, plain = svc.issue_key(request.form.get("name", ""), user_id=current_user.id)
        db.session.commit()
    except RuleError as e:
        db.session.rollback()
        flash(str(e), "error")
        return redirect(url_for("telemetry.index"))
    # Shown once, on this response only; never stored, logged or flashed into the session cookie.
    return render_template("telemetry/key_issued.html", k=k, plain=plain)


@bp.route("/keys/<int:key_id>/revoke", methods=["POST"])
@login_required
@require(P.API_KEYS)
def key_revoke(key_id):
    k = db.session.get(ApiKey, key_id)
    if k is None:
        abort(404)
    try:
        svc.revoke_key(k)
        db.session.commit()
        flash(f"Key {k.prefix}… revoked.", "success")
    except RuleError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("telemetry.index"))


@bp.route("/assets/<int:asset_id>")
@login_required
@require(P.SERVICE_VIEW)
def asset(asset_id):
    a = db.session.get(Asset, asset_id)
    if a is None:
        abort(404)
    if not can_see_asset(a):
        refuse("asset outside scope", asset_id=asset_id)
    latest = svc.latest_by_metric(a)
    metric = request.args.get("metric") or (latest[0]["metric"] if latest else None)
    return render_template("telemetry/asset.html", asset=a, latest=latest, metric=metric,
                           rows=svc.history(a, metric) if metric else [], breaches=svc.open_breaches([a.id]))
