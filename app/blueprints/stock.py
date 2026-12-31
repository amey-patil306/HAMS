"""EAMS FRS slice 2 screens: spare parts, stock points, balances, ledger, and the spares
panel on tickets and work orders."""
from __future__ import annotations

from decimal import Decimal

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import login_required
from sqlalchemy import func, select

from ..extensions import db
from ..models import Part, Reservation, StockLot, StockMove, StockPoint, Ticket, WorkOrder
from ..security import P, can, can_see_asset, or_search, refuse, require
from ..services import assets as asset_svc
from ..services import masters as master_svc
from ..services import stock as svc
from ..services.common import RuleError
from ._helpers import int_arg, paginate

bp = Blueprint("stock", __name__, url_prefix="/stock")


def _get(model, oid):
    obj = db.session.get(model, oid)
    if obj is None:
        abort(404)
    return obj


def _flash_errors(e: RuleError):
    for msg in e.errors.values():
        flash(msg, "error")


def _bool(name: str) -> bool:
    return request.form.get(name) in ("1", "on", "true")


def _opt_money(raw, field):
    if raw in (None, ""):
        return None
    try:
        return asset_svc.parse_decimal(raw)
    except ValueError as e:
        raise RuleError({field: str(e)}) from None


def _opt_date(raw, field):
    if not raw:
        return None
    try:
        return asset_svc.parse_date(raw)
    except ValueError as e:
        raise RuleError({field: str(e)}) from None


# ============================================================================ balances

@bp.route("/")
@login_required
@require(P.STOCK_VIEW)
def index():
    state = request.args.get("state", "")
    rows = svc.balances(stock_point_id=int_arg("point"), q=request.args.get("q", "").strip() or None)
    counts = {k: sum(1 for r in rows if r.state == k) for k in ("out", "low", "expiring")}
    if state:
        rows = [r for r in rows if r.state == state]
    return render_template("stock/index.html", rows=rows, counts=counts, state=state, points=svc.options_points(),
                           value=svc.money(sum((r.value for r in rows), Decimal(0))), fmt_qty=svc.fmt_qty)


@bp.route("/moves")
@login_required
@require(P.STOCK_VIEW)
def moves():
    stmt = select(StockMove)
    if int_arg("part"):
        stmt = stmt.where(StockMove.part_id == int_arg("part"))
    if int_arg("point"):
        stmt = stmt.where(StockMove.stock_point_id == int_arg("point"))
    kind = request.args.get("kind", "")
    if kind in StockMove.KIND_LABELS:
        stmt = stmt.where(StockMove.kind == kind)
    page = paginate(stmt.order_by(StockMove.id.desc()))
    return render_template("stock/moves.html", page=page, kind=kind, kinds=StockMove.KIND_LABELS,
                           parts=svc.options_parts(), points=svc.options_points(), fmt_qty=svc.fmt_qty)


# ============================================================================ parts

@bp.route("/parts")
@login_required
@require(P.STOCK_VIEW)
def parts():
    stmt = select(Part)
    q = request.args.get("q", "").strip()
    if q:
        stmt = stmt.where(or_search([Part.code, Part.name, Part.group], q))
    if request.args.get("show") != "all":
        stmt = stmt.where(Part.active.is_(True))
    page = paginate(stmt.order_by(func.lower(Part.code)))
    on_hand = {pid: Decimal(v) for pid, v in db.session.execute(
        select(StockLot.part_id, func.sum(StockLot.qty)).group_by(StockLot.part_id))}
    return render_template("stock/parts.html", page=page, q=q, on_hand=on_hand, fmt_qty=svc.fmt_qty)


PART_FIELDS = ("code", "name", "unit", "group", "make_id", "standard_cost", "mrp", "notes")


@bp.route("/parts/new", methods=["GET", "POST"])
@bp.route("/parts/<int:part_id>/edit", methods=["GET", "POST"])
@login_required
@require(P.STOCK_MANAGE)
def part_edit(part_id=None):
    part = _get(Part, part_id) if part_id else None
    errors = {}
    if request.method == "POST":
        f = request.form
        try:
            code = " ".join(f.get("code", "").split()).upper()
            name = " ".join(f.get("name", "").split())
            if not code:
                errors["code"] = "required"
            if not name:
                errors["name"] = "required"
            if code and db.session.execute(select(Part.id).where(func.lower(Part.code) == code.lower(),
                                                                Part.id != (part.id if part else -1))).first():
                errors["code"] = "is already used by another part"
            if errors:
                raise RuleError(errors)
            p = part or Part()
            p.code, p.name = code[:40], name[:200]
            p.unit = " ".join(f.get("unit", "").split())[:20] or "nos"
            p.group = " ".join(f.get("group", "").split())[:60] or None
            p.make_id = int(f["make_id"]) if f.get("make_id", "").isdigit() else None
            p.is_consumable, p.tracks_batch, p.tracks_expiry = _bool("is_consumable"), _bool("tracks_batch"), _bool("tracks_expiry")
            p.standard_cost = _opt_money(f.get("standard_cost"), "standard_cost")
            p.mrp = _opt_money(f.get("mrp"), "mrp")
            p.notes = f.get("notes", "").strip() or None
            p.active = _bool("active") if part else True
            db.session.add(p)
            db.session.commit()
            flash(f"Part {p.code} saved.", "success")
            return redirect(url_for("stock.part", part_id=p.id))
        except RuleError as e:
            db.session.rollback()
            errors = e.errors
    return render_template("stock/part_form.html", part=part, errors=errors, form=request.form,
                           makes=master_svc.options("make", part.make_id if part else None))


@bp.route("/parts/<int:part_id>")
@login_required
@require(P.STOCK_VIEW)
def part(part_id):
    p = _get(Part, part_id)
    lots = list(db.session.execute(select(StockLot).where(StockLot.part_id == p.id, StockLot.qty != 0)
                                   .order_by(StockLot.stock_point_id, StockLot.expiry_date.is_(None),
                                             StockLot.expiry_date, StockLot.id)).scalars())
    recent = list(db.session.execute(select(StockMove).where(StockMove.part_id == p.id)
                                     .order_by(StockMove.id.desc()).limit(50)).scalars())
    res = list(db.session.execute(select(Reservation).where(Reservation.part_id == p.id, Reservation.status == "open")
                                  .order_by(Reservation.id)).scalars())
    return render_template("stock/part.html", part=p, balances=svc.balances(part_id=p.id), lots=lots, recent=recent,
                           reservations=res, points=svc.options_points(), fmt_qty=svc.fmt_qty)


@bp.route("/parts/<int:part_id>/<action>", methods=["POST"])
@login_required
@require(P.STOCK_MANAGE)
def part_action(part_id, action):
    p = _get(Part, part_id)
    f = request.form
    try:
        if action == "receive":
            m = svc.receive(p, svc._point(f.get("stock_point_id")), svc.qty(f.get("qty")),
                            unit_cost=_opt_money(f.get("unit_cost"), "unit_cost"), batch_no=f.get("batch_no"),
                            expiry_date=_opt_date(f.get("expiry_date"), "expiry_date"), note=f.get("note"))
            msg = f"Received {svc.fmt_qty(m.qty)} {p.unit} into {m.stock_point.name}."
        elif action == "transfer":
            svc.transfer(p, svc._point(f.get("stock_point_id")), svc._point(f.get("to_stock_point_id"), "to_stock_point_id"),
                         svc.qty(f.get("qty")), note=f.get("note"))
            msg = "Transferred."
        elif action == "level":
            svc.set_level(p, svc._point(f.get("stock_point_id")), bin=f.get("bin"), min_qty=f.get("min_qty"),
                          reorder_qty=f.get("reorder_qty"), max_qty=f.get("max_qty"))
            msg = "Bin and reorder levels saved."
        elif action == "adjust":
            lot = _get(StockLot, int(f.get("lot_id") or 0))
            if lot.part_id != p.id:
                abort(404)
            m = svc.adjust(lot, svc.qty(f.get("counted"), field="counted", allow_zero=True), reason=f.get("reason", ""))
            msg = "No difference — nothing recorded." if m is None else f"Adjusted by {svc.fmt_qty(m.qty)} {p.unit}."
        else:
            abort(404)
        db.session.commit()
        flash(msg, "success")
    except RuleError as e:
        db.session.rollback()
        _flash_errors(e)
    return redirect(url_for("stock.part", part_id=p.id))


# ============================================================================ stock points

@bp.route("/points", methods=["GET", "POST"])
@login_required
@require(P.STOCK_VIEW)
def points():
    errors, editing = {}, None
    if request.method == "POST":
        if not can(P.STOCK_MANAGE):
            refuse("stock point edit")
        f = request.form
        editing = _get(StockPoint, int(f["id"])) if f.get("id", "").isdigit() else None
        try:
            name = " ".join(f.get("name", "").split())
            if not name:
                raise RuleError({"name": "required"})
            if db.session.execute(select(StockPoint.id).where(func.lower(StockPoint.name) == name.lower(),
                                                             StockPoint.id != (editing.id if editing else -1))).first():
                raise RuleError({"name": "is already used"})
            markup = _opt_money(f.get("markup_percent"), "markup_percent") or Decimal(0)
            if markup > 500:
                raise RuleError({"markup_percent": "must be 0–500"})
            sp = editing or StockPoint()
            sp.name, sp.code = name[:120], (f.get("code", "").strip().upper()[:20] or None)
            sp.location_id = int(f["location_id"]) if f.get("location_id", "").isdigit() else None
            sp.department_id = int(f["department_id"]) if f.get("department_id", "").isdigit() else None
            sp.markup_percent = markup
            sp.active = _bool("active") if editing else True
            db.session.add(sp)
            db.session.commit()
            flash(f"Stock point {sp.name} saved.", "success")
            return redirect(url_for("stock.points"))
        except RuleError as e:
            db.session.rollback()
            errors = e.errors
    rows = list(db.session.execute(select(StockPoint).order_by(func.lower(StockPoint.name))).scalars())
    edit_id = int_arg("edit")
    editing = editing or (db.session.get(StockPoint, edit_id) if edit_id else None)
    return render_template("stock/points.html", rows=rows, editing=editing, errors=errors, form=request.form,
                           locations=master_svc.options("location"), departments=master_svc.options("department"))


# ============================================================================ job panel (tickets / work orders)

def _job(kind: str, job_id: int):
    model = {"ticket": Ticket, "wo": WorkOrder}.get(kind)
    if model is None:
        abort(404)
    job = _get(model, job_id)
    if not can_see_asset(job.asset):
        refuse("job outside scope", kind=kind, job_id=job_id)
    return job


def job_url(kind: str, job) -> str:
    return url_for("service.ticket", ticket_id=job.id) if kind == "ticket" else url_for("service.work_order", wo_id=job.id)


def spares_context(*, ticket: Ticket | None = None, work_order: WorkOrder | None = None) -> dict:
    """Template context for the spares panel on a ticket or work order page."""
    if not (can(P.STOCK_VIEW) or can(P.STOCK_ISSUE)):
        return {"spares": None}
    moves = svc.moves_for(ticket=ticket, work_order=work_order)
    from ..services.hierarchy import bom_for
    returned = {m.id: svc.returned_qty(m) for m in moves if m.kind == "issue"}
    return {"spares": {
        "kind": "ticket" if ticket else "wo", "job": ticket or work_order, "moves": moves, "returned": returned,
        "reservations": svc.reservations_for(ticket=ticket, work_order=work_order),
        "cost": svc.spares_cost(moves), "parts": svc.options_parts(), "points": svc.options_points(),
        "fmt_qty": svc.fmt_qty, "bom": bom_for((ticket or work_order).asset),
        "open": (ticket.status not in ("resolved", "qa_verified", "closed")) if ticket else (work_order.status == "open"),
    }}


@bp.route("/job/<kind>/<int:job_id>/<action>", methods=["POST"])
@login_required
@require(P.STOCK_ISSUE)
def job_action(kind, job_id, action):
    job = _job(kind, job_id)
    ref = {"ticket": job} if kind == "ticket" else {"work_order": job}
    f = request.form
    try:
        if action in ("reserve", "issue"):
            part = svc._part(f.get("part_id"))
            sp = svc._point(f.get("stock_point_id"))
            q = svc.qty(f.get("qty"))
            if action == "reserve":
                svc.reserve(part, sp, q, **ref)
                msg = f"Reserved {svc.fmt_qty(q)} {part.unit} of {part.code}."
            else:
                svc.issue(part, sp, q, note=f.get("note"), **ref)
                msg = f"Issued {svc.fmt_qty(q)} {part.unit} of {part.code}."
        elif action == "return":
            m = _get(StockMove, int(f.get("move_id") or 0))
            if (kind == "ticket" and m.ticket_id != job.id) or (kind == "wo" and m.work_order_id != job.id):
                abort(404)
            svc.return_unused(m, svc.qty(f.get("qty")), note=f.get("note"))
            msg = "Returned to stock."
        elif action == "cancel":
            r = _get(Reservation, int(f.get("reservation_id") or 0))
            if (kind == "ticket" and r.ticket_id != job.id) or (kind == "wo" and r.work_order_id != job.id):
                abort(404)
            svc.cancel_reservation(r)
            msg = "Reservation released."
        else:
            abort(404)
        db.session.commit()
        flash(msg, "success")
    except RuleError as e:
        db.session.rollback()
        _flash_errors(e)
    return redirect(job_url(kind, job) + "#spares")
