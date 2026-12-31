"""EAMS FRS slice 1 screens: goods received notes (FR-2.1), the CWIP register (FR-2.2) and
commissioning (FR-2.3)."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, select

from ..extensions import db
from ..models import Asset, Category, Grn, GrnStatus, Supplier
from ..security import P, can, can_see_asset, or_search, refuse, require, scope_assets
from ..services import attachments as att_svc
from ..services import commissioning as com_svc
from ..services import grn as grn_svc
from ..services import stock as stock_svc
from ..services import masters as master_svc
from ..services.common import RuleError, today
from ._helpers import paginate

bp = Blueprint("procurement", __name__)

EXTRA_BLANK_ROWS = 3


def _grn(grn_id: int) -> Grn:
    g = db.session.get(Grn, grn_id)
    if g is None:
        abort(404)
    return g


def _line_options() -> dict:
    cats = {c.id: c for c in db.session.execute(select(Category)).scalars()}
    all_cats = master_svc.options("category")
    return {
        "category_id": [o for o in all_cats if cats[o[0]].parent_id is None],
        "sub_category_id": [o for o in all_cats if cats[o[0]].parent_id is not None],
        "make_id": master_svc.options("make"),
        "model_id": master_svc.options("model"),
    }


def _form_lines() -> list[dict]:
    """Rows are posted as l-<n>-<field>; collect them in row order."""
    rows: dict[int, dict] = {}
    for key, value in request.form.items():
        if key.startswith("l-"):
            try:
                _, n, field = key.split("-", 2)
                rows.setdefault(int(n), {})[field] = value
            except ValueError:
                continue
    return [rows[n] for n in sorted(rows)]


# ============================================================================ GRN list / form

@bp.route("/grn")
@login_required
@require(P.GRN_VIEW)
def grns():
    stmt = select(Grn).join(Supplier, Supplier.id == Grn.supplier_id)
    show = request.args.get("show", "all")
    if show in {s.value for s in GrnStatus}:
        stmt = stmt.where(Grn.status == show)
    q = request.args.get("q", "").strip()
    if q:
        stmt = stmt.where(or_search([Grn.number, Grn.po_number, Grn.invoice_number, Supplier.name], q))
    page = paginate(stmt.order_by(Grn.id.desc()))
    calcs = {g.id: grn_svc.compute(g) for g in page.items}
    return render_template("procurement/grns.html", page=page, calcs=calcs, show=show, q=q,
                           cwip_count=db.session.execute(select(func.count()).select_from(
                               grn_svc.cwip_query().subquery())).scalar_one(),
                           cwip_value=grn_svc.cwip_value())


def _render_form(grn: Grn | None, header: dict, lines: list[dict], errors: dict | None = None):
    rows = request.args.get("rows", type=int) or 0
    lines = list(lines) + [grn_svc.blank_line() for _ in range(max(EXTRA_BLANK_ROWS, rows))]
    # Templates use StrictUndefined: give every row and the header all their keys.
    lines = [{f: ln.get(f) for f in grn_svc.LINE_FIELDS} for ln in lines]
    header = {f: header.get(f) for f in grn_svc.HEADER_FIELDS}
    return render_template("procurement/grn_form.html", grn=grn, h=header, lines=lines, errors=errors or {},
                           suppliers=master_svc.options("supplier", _int_or_none(header.get("supplier_id"))),
                           departments=master_svc.options("department"), locations=master_svc.options("location"),
                           opts=_line_options(), tax_modes=grn_svc.TAX_MODES, kinds=grn_svc.LINE_KINDS,
                           stock_points=stock_svc.options_points(), parts=stock_svc.options_parts())


def _int_or_none(v) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _header_of(grn: Grn) -> dict:
    return {f: getattr(grn, f) for f in grn_svc.HEADER_FIELDS}


@bp.route("/grn/new", methods=["GET", "POST"])
@bp.route("/grn/<int:grn_id>/edit", methods=["GET", "POST"])
@login_required
@require(P.GRN_MANAGE)
def grn_edit(grn_id: int | None = None):
    grn = _grn(grn_id) if grn_id else None
    if grn is not None and not grn.is_draft:
        flash("A posted or cancelled GRN cannot be changed.", "error")
        return redirect(url_for("procurement.grn", grn_id=grn.id))
    if request.method == "POST":
        header = {f: request.form.get(f) for f in grn_svc.HEADER_FIELDS}
        header["itc_claimable"] = request.form.get("itc_claimable")
        lines = _form_lines()
        try:
            grn = grn_svc.save_draft(grn, header, lines, user_id=current_user.id)
            db.session.commit()
            flash(f"{grn.number} saved as draft. Check the figures, then post it to create the assets.", "success")
            return redirect(url_for("procurement.grn", grn_id=grn.id))
        except RuleError as e:
            db.session.rollback()
            flash("Not saved — please correct the highlighted fields.", "error")
            return _render_form(grn, header, lines, e.errors)
    if grn is not None:
        return _render_form(grn, _header_of(grn), grn_svc.line_dicts(grn))
    return _render_form(None, {"grn_date": today(), "tax_mode": "exclusive", "freight": "", "installation": ""}, [])


@bp.route("/grn/<int:grn_id>")
@login_required
@require(P.GRN_VIEW)
def grn(grn_id):
    g = _grn(grn_id)
    return render_template("procurement/grn.html", grn=g, calc=grn_svc.compute(g), kinds=grn_svc.LINE_KINDS,
                           tolerance=grn_svc.INVOICE_TOLERANCE)


@bp.route("/grn/<int:grn_id>/<action>", methods=["POST"])
@login_required
@require(P.GRN_MANAGE)
def grn_action(grn_id, action):
    g = _grn(grn_id)
    try:
        if action == "post":
            created = grn_svc.post(g, user_id=current_user.id)
            db.session.commit()
            flash(f"{g.number} posted. {len(created)} asset(s) registered and held in CWIP until commissioned.",
                  "success")
        elif action == "cancel":
            grn_svc.cancel(g)
            db.session.commit()
            flash(f"{g.number} cancelled.", "success")
        else:
            abort(404)
    except RuleError as e:
        db.session.rollback()
        for msg in e.errors.values():
            flash(msg, "error")
    return redirect(url_for("procurement.grn", grn_id=grn_id))


# ============================================================================ CWIP / commissioning

@bp.route("/commissioning")
@login_required
def commissioning():
    if not (can(P.ASSET_COMMISSION) or can(P.GRN_VIEW)):
        refuse("commissioning")
    stmt = scope_assets(grn_svc.cwip_query())
    q = request.args.get("q", "").strip()
    if q:
        stmt = stmt.where(or_search([Asset.tag, Asset.name, Asset.serial_no], q))
    page = paginate(stmt.order_by(Asset.created_at, Asset.id))
    return render_template("procurement/commissioning.html", page=page, q=q,
                           total_value=grn_svc.cwip_value(stmt) if can(P.FINANCE_VIEW) else None, today=today())


@bp.route("/assets/<int:asset_id>/commission", methods=["GET", "POST"])
@login_required
@require(P.ASSET_COMMISSION)
def commission(asset_id):
    a = db.session.get(Asset, asset_id)
    if a is None:
        abort(404)
    if not can_see_asset(a):
        refuse("asset outside user's scope", asset_id=asset_id)
    errors: dict = {}
    if request.method == "POST":
        f = request.form
        try:
            upload = request.files.get("warranty_file")
            if upload and upload.filename:
                if not can(P.ATTACH_UPLOAD):
                    refuse("attach upload", asset_id=asset_id)
                att_svc.save(upload, entity_type="asset", entity_id=a.id, kind="warranty", user_id=current_user.id)
            on = None
            if f.get("commissioned_on"):
                from ..services.assets import parse_date
                try:
                    on = parse_date(f.get("commissioned_on"))
                except ValueError as e:
                    raise RuleError({"commissioned_on": str(e)}) from None
            rec = com_svc.commission(
                a, results={k: f.get(f"check_{k}", "") for k in com_svc.CHECKS},
                baseline_readings=f.get("baseline_readings", ""), commissioned_on=on,
                no_warranty_reason=f.get("no_warranty_reason"), remarks=f.get("remarks"),
                location_id=int(f.get("location_id") or 0) or None,
                department_id=int(f.get("department_id") or 0) or None, user_id=current_user.id)
            db.session.commit()
            if rec.outcome == "pass":
                flash(f"{a.tag} commissioned and capitalised on {rec.commissioned_on:%d-%m-%Y}. "
                      "Depreciation starts from this date.", "success")
            else:
                flash(f"Commissioning FAILED and was recorded. {a.tag} stays in CWIP until it passes.", "error")
            return redirect(url_for("assets.detail", asset_id=a.id))
        except RuleError as e:
            db.session.rollback()
            errors = e.errors
            flash("Not saved — please correct the highlighted fields.", "error")
    return render_template("procurement/commission_form.html", asset=a, checks=com_svc.CHECKS,
                           must_pass=com_svc.MUST_PASS, results=com_svc.RESULTS, errors=errors, form=request.form,
                           has_warranty=com_svc.has_warranty_document(a), history=com_svc.history(a),
                           departments=master_svc.options("department"), locations=master_svc.options("location"),
                           today=today())
