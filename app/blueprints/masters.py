"""FR-04 master lists: one generic screen set driven by services.masters.SPECS."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import login_required
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import Asset, AssetClass
from ..security import P, or_search, require
from ..services import assets as asset_svc
from ..services import masters as svc
from ._helpers import paginate

bp = Blueprint("masters", __name__, url_prefix="/masters")


def _spec(kind: str) -> svc.MasterSpec:
    spec = svc.SPECS.get(kind)
    if spec is None:
        abort(404)
    return spec


@bp.route("/")
@login_required
@require(P.MASTERS_MANAGE)
def home():
    return redirect(url_for("masters.index", kind="department"))


@bp.route("/<kind>")
@login_required
@require(P.MASTERS_MANAGE)
def index(kind):
    spec = _spec(kind)
    m = spec.model
    stmt = select(m)
    q = request.args.get("q", "").strip()
    if q:
        stmt = stmt.where(or_search([getattr(m, c) for c in spec.search], q))
    show = request.args.get("show", "active")
    if show == "active":
        stmt = stmt.where(m.active.is_(True))
    elif show == "inactive":
        stmt = stmt.where(m.active.is_(False))
    stmt = stmt.order_by(func.lower(m.name))
    page = paginate(stmt)
    counts = {}
    asset_refs = [col for model, col in spec.references if model is Asset]
    if page.items and asset_refs:
        ids = [o.id for o in page.items]
        for col in asset_refs:
            for oid, n in db.session.execute(select(getattr(Asset, col), func.count()).where(
                    getattr(Asset, col).in_(ids)).group_by(getattr(Asset, col))):
                counts[oid] = counts.get(oid, 0) + n
    return render_template("masters/list.html", spec=spec, specs=svc.SPECS, page=page, q=q, show=show,
                           counts=counts, class_labels={c.value: c.label for c in AssetClass})


def _parse_form(spec: svc.MasterSpec) -> tuple[dict, dict]:
    values, errors = {}, {}
    for f in spec.fields:
        raw = request.form.get(f.name, "")
        raw = raw.strip() if isinstance(raw, str) else raw
        if f.kind == "bool":
            values[f.name] = request.form.get(f.name) == "1"
            continue
        if f.kind == "json_list":
            values[f.name] = [x for x in request.form.getlist(f.name) if x in asset_svc.FIELD_LABELS]
            continue
        if f.kind == "skills":
            from ..services.settings import skill_catalogue
            allowed = set(skill_catalogue())
            values[f.name] = [x for x in request.form.getlist(f.name) if x in allowed]
            continue
        if f.required and not raw:
            errors[f.name] = "required"
            continue
        if not raw:
            values[f.name] = None
        elif f.kind in ("int", "fk"):
            try:
                values[f.name] = int(raw)
            except ValueError:
                errors[f.name] = "must be a number"
        elif f.kind == "select" and f.options and raw not in {o[0] for o in f.options}:
            errors[f.name] = "choose from the list"
        else:
            values[f.name] = " ".join(raw.split()) if f.name != "address" else raw
        if f.kind == "fk" and values.get(f.name):
            target = db.session.get(svc.SPECS[f.fk].model, values[f.name])
            if target is None or not target.active:
                errors[f.name] = "choose an active entry"
        if asset_svc.contains_secret(values.get(f.name)):
            errors[f.name] = "must not contain passwords or recovery keys"
    if spec.kind == "category":
        values["depreciation_method"] = values.get("depreciation_method") or "SLM"
        if values.get("residual_percent") is None:
            values["residual_percent"] = 5
        elif not 0 <= values["residual_percent"] < 100:
            errors["residual_percent"] = "between 0 and 99"
        if values["depreciation_method"] == "UOP":
            if not values.get("uop_meter"):
                errors["uop_meter"] = "choose the meter for units of production"
            if not values.get("uop_total_units") or values["uop_total_units"] <= 0:
                errors["uop_total_units"] = "enter the units expected over the asset's life"
    if spec.kind == "category" and values.get("parent_id"):
        parent = db.session.get(svc.SPECS["category"].model, values["parent_id"])
        if parent is not None and parent.parent_id is not None:
            errors["parent_id"] = "only two levels: choose a main category"
    return values, errors


def _fk_options(spec, obj=None):
    out = {}
    for f in spec.fields:
        if f.kind == "fk":
            opts = svc.options(f.fk, include_inactive_id=getattr(obj, f.name, None) if obj else None)
            if spec.kind == "category" and f.name == "parent_id":
                cats = {c.id: c for c in db.session.execute(select(svc.SPECS["category"].model)).scalars()}
                opts = [o for o in opts if cats[o[0]].parent_id is None and (obj is None or o[0] != obj.id)]
            out[f.name] = opts
    return out


@bp.route("/<kind>/new", methods=["GET", "POST"])
@bp.route("/<kind>/<int:obj_id>/edit", methods=["GET", "POST"])
@login_required
@require(P.MASTERS_MANAGE)
def edit(kind, obj_id=None):
    spec = _spec(kind)
    obj = db.session.get(spec.model, obj_id) if obj_id else None
    if obj_id and obj is None:
        abort(404)
    errors, values = {}, {}
    if request.method == "POST":
        values, errors = _parse_form(spec)
        if not errors:
            target = obj or spec.model()
            for k, v in values.items():
                setattr(target, k, v)
            if obj is None:
                db.session.add(target)
            try:
                db.session.commit()
                flash(f"{spec.singular.capitalize()} saved.", "success")
                return redirect(url_for("masters.index", kind=kind))
            except IntegrityError:
                db.session.rollback()
                errors["code" if kind == "failure_code" else "name"] = \
                    "an entry with this name already exists (search inactive entries too)"
    return render_template("masters/form.html", spec=spec, obj=obj, values=values, errors=errors,
                           fk_options=_fk_options(spec, obj), field_labels=asset_svc.FIELD_LABELS)


@bp.route("/<kind>/<int:obj_id>/toggle", methods=["POST"])
@login_required
@require(P.MASTERS_MANAGE)
def toggle(kind, obj_id):
    spec = _spec(kind)
    obj = db.session.get(spec.model, obj_id)
    if obj is None:
        abort(404)
    if obj.merged_into_id:
        flash("A merged entry cannot be re-activated.", "error")
    else:
        obj.active = not obj.active
        db.session.commit()
        flash(f"'{obj.name}' is now {'active' if obj.active else 'inactive'}. Existing records keep it.", "success")
    return redirect(request.referrer or url_for("masters.index", kind=kind))


@bp.route("/<kind>/merge", methods=["GET", "POST"])
@login_required
@require(P.MASTERS_MANAGE)
def merge(kind):
    spec = _spec(kind)
    if request.method == "POST":
        try:
            source_id = int(request.form.get("source_id", ""))
            target_id = int(request.form.get("target_id", ""))
            counts = svc.merge(kind, source_id, target_id)
            db.session.commit()
            moved = sum(counts.values())
            flash(f"Merged. {moved} linked record(s) now point at the kept entry.", "success")
            return redirect(url_for("masters.index", kind=kind))
        except (ValueError, svc.MergeError) as e:
            db.session.rollback()
            flash(f"Not merged: {e}" if isinstance(e, svc.MergeError) else "Choose both entries.", "error")
    return render_template("masters/merge.html", spec=spec, options=svc.options(kind),
                           source_id=request.args.get("source", type=int))
