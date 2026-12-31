"""Asset register screens: FR-05 record, FR-06 status actions, FR-07 search and export,
labels (FR-16) and the scan landing page."""
from __future__ import annotations

import base64
from urllib.parse import quote

from flask import Blueprint, Response, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from ..extensions import db
from ..models import (Asset, AssetEvent, AssetModel, AssetStatus, AuditEntry, Category, Criticality, Department,
                      EventType, Location, Make, Supplier)
from ..security import (P, can, can_see_asset, editable_fields, hidden_fields, or_search, refuse, require,
                        scope_assets)
from ..services import assets as svc
from ..services import audit, exports, settings
from ..services import masters as master_svc
from ..utils import fmt_date
from ._helpers import int_arg, paginate, sort_url

bp = Blueprint("assets", __name__, url_prefix="/assets")

SECTIONS = [
    ("Identification", ["tag", "name", "category_id", "sub_category_id", "make_id", "model_id", "serial_no", "rfid",
                        "criticality"]),
    ("Placement and custody", ["department_id", "location_id", "custodian", "assigned_user"]),
    ("Purchase and finance", ["supplier_id", "po_number", "invoice_number", "invoice_date", "purchase_date", "cost",
                              "funding_source", "useful_life_years"]),
    ("Warranty and installation", ["installation_date", "warranty_start", "warranty_end"]),
    ("IT details", ["computer_name", "configuration"]),
    ("Medical equipment", ["regulatory_number"]),
    ("Notes", ["remarks"]),
]
FK_KIND = {"category_id": "category", "sub_category_id": "category", "make_id": "make", "model_id": "model",
           "supplier_id": "supplier", "department_id": "department", "location_id": "location"}
TEXTAREA = {"configuration", "remarks"}
SORTS = {"tag": func.lower(Asset.tag), "name": func.lower(Asset.name), "status": Asset.status,
         "warranty_end": Asset.warranty_end, "cost": Asset.cost, "serial": func.lower(Asset.serial_no),
         "updated": Asset.updated_at}
FILTER_KEYS = ("q", "status", "department", "category", "supplier", "criticality", "location", "make", "not_seen")


# ----------------------------------------------------------------------------- helpers

def get_visible_asset(asset_id: int) -> Asset:
    asset = db.session.get(Asset, asset_id)
    if asset is None:
        abort(404)
    if not can_see_asset(asset):
        refuse("asset outside user's scope", asset_id=asset_id)
    return asset


def filtered_query():
    """Build the asset query from request filters, already limited to the user's scope."""
    stmt = scope_assets(select(Asset))
    a = request.args
    hidden = hidden_fields()
    if q := a.get("q", "").strip():
        cols = [Asset.tag, Asset.name, Asset.serial_no, Asset.rfid, Asset.computer_name]
        if "assigned_user" not in hidden:
            cols += [Asset.assigned_user, Asset.custodian]
        stmt = stmt.where(or_search(cols, q))
    if (s := a.get("status")) in {x.value for x in AssetStatus}:
        stmt = stmt.where(Asset.status == s)
    elif s == "active":
        stmt = stmt.where(Asset.status.notin_([AssetStatus.DISPOSED.value]))
    for key, col in (("department", Asset.department_id), ("supplier", Asset.supplier_id),
                     ("location", Asset.location_id), ("make", Asset.make_id)):
        v = int_arg(key)
        if v is not None:
            stmt = stmt.where(col == v)
    if (v := int_arg("category")) is not None:
        stmt = stmt.where((Asset.category_id == v) | (Asset.sub_category_id == v))
    if a.get("department") == "none":
        stmt = stmt.where(Asset.department_id.is_(None))
    if (c := a.get("criticality")) in {x.value for x in Criticality}:
        stmt = stmt.where(Asset.criticality == c)
    if (w := a.get("warranty_before")):
        try:
            stmt = stmt.where(Asset.warranty_end <= svc.parse_date(w))
        except ValueError:
            pass
    if (w := a.get("warranty_after")):
        try:
            stmt = stmt.where(Asset.warranty_end >= svc.parse_date(w))
        except ValueError:
            pass
    if a.get("not_seen") == "1":  # FR-18: not seen for N days (Settings)
        from datetime import datetime, time, timedelta
        from ..utils import IST, today_local
        try:
            days = int(settings.get("not_seen_days") or 180)
        except ValueError:
            days = 180
        cutoff = datetime.combine(today_local() - timedelta(days=days), time.min, tzinfo=IST)
        stmt = stmt.where(Asset.status.notin_([AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value,
                                               AssetStatus.MISSING.value]),
                          func.coalesce(Asset.last_seen_at, Asset.created_at) < cutoff)
    sort = a.get("sort", "tag")
    desc = sort.startswith("-")
    key = sort.lstrip("-")
    if key == "cost" and "cost" in hidden:
        key = "tag"
    col = SORTS.get(key, SORTS["tag"])
    stmt = stmt.order_by(col.desc() if desc else col.asc(), Asset.id)
    return stmt


def filter_summary() -> str:
    parts = []
    a = request.args
    if a.get("q"):
        parts.append(f"search '{a['q']}'")
    if a.get("status"):
        parts.append("status " + (AssetStatus(a["status"]).label if a["status"] in {x.value for x in AssetStatus} else a["status"]))
    for key, model in (("department", Department), ("category", Category), ("supplier", Supplier),
                       ("location", Location), ("make", Make)):
        v = int_arg(key)
        if v and (obj := db.session.get(model, v)):
            parts.append(f"{key} {obj.name}")
    if a.get("criticality"):
        parts.append(f"criticality {a['criticality']}")
    return ", ".join(parts)


def filter_options():
    return {k: master_svc.options(k) for k in ("department", "category", "supplier", "location", "make")}


def form_options(asset: Asset | None = None):
    opts = {}
    for f, kind in FK_KIND.items():
        current = getattr(asset, f) if asset is not None else None
        opts[f] = master_svc.options(kind, include_inactive_id=current)
    cats = {c.id: c for c in db.session.execute(select(Category)).scalars()}
    opts["category_id"] = [o for o in opts["category_id"] if cats[o[0]].parent_id is None]
    opts["sub_category_id"] = [(o[0], o[1]) for o in opts["sub_category_id"] if cats[o[0]].parent_id is not None]
    return opts


# ----------------------------------------------------------------------------- list / export

@bp.route("/")
@login_required
@require(P.ASSET_VIEW)
def index():
    page = paginate(filtered_query())
    return render_template("assets/list.html", page=page, filters=filter_options(), hidden=hidden_fields(),
                           sort_url=sort_url, args=request.args, statuses=list(AssetStatus),
                           criticalities=[c.value for c in Criticality], summary=filter_summary())


EXPORT_COLUMNS = [
    ("tag", "Asset tag"), ("name", "Name"), ("category", "Category"), ("sub_category", "Sub-category"),
    ("make", "Make"), ("model", "Model"), ("serial_no", "Serial no."), ("status", "Status"),
    ("department", "Department"), ("location", "Location"), ("custodian", "Custodian"),
    ("assigned_user", "Assigned user"), ("computer_name", "Computer name"), ("criticality", "Criticality"),
    ("supplier", "Supplier"), ("po_number", "PO number"), ("invoice_number", "Invoice no."),
    ("invoice_date", "Invoice date"), ("purchase_date", "Purchase date"), ("cost", "Cost (₹)"),
    ("funding_source", "Funding source"), ("installation_date", "Installed"), ("warranty_start", "Warranty start"),
    ("warranty_end", "Warranty end"), ("rfid", "RFID"), ("regulatory_number", "Regulatory no."),
    ("last_seen_location", "Last seen at"), ("last_seen_at", "Last seen on"), ("remarks", "Remarks"),
]
_REL = {"category": "category_id", "sub_category": "sub_category_id", "make": "make_id", "model": "model_id",
        "supplier": "supplier_id", "department": "department_id", "location": "location_id"}


def _export_value(a: Asset, key: str):
    if key == "status":
        return a.status_label
    if key == "model":
        return a.model.name if a.model else ""
    if key in _REL:
        obj = getattr(a, key)
        return obj.name if obj else ""
    return getattr(a, key)


@bp.route("/export.<fmt>")
@login_required
@require(P.ASSET_VIEW, P.ASSET_EXPORT)
def export(fmt):
    if fmt not in ("xlsx", "csv"):
        abort(404)
    hidden = hidden_fields()
    cols = [(k, h) for k, h in EXPORT_COLUMNS if k not in hidden and _REL.get(k) not in hidden]
    rows = [[_export_value(a, k) for k, _ in cols] for a in db.session.execute(filtered_query()).unique().scalars()]
    headers = [h for _, h in cols]
    summary = filter_summary()
    audit.log("export", entity_type="asset", summary=f"Asset register ({fmt}), {len(rows)} rows",
              context={"filters": request.args.to_dict()})
    db.session.commit()
    name = "asset-register"
    if fmt == "xlsx":
        data = exports.to_xlsx("Asset register", headers, rows, hospital=settings.get("hospital_name"),
                               prepared_by=f"{current_user.full_name} ({current_user.username})", filters=summary)
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        data, mime = exports.to_csv(headers, rows), "text/csv"
    return Response(data, mimetype=mime, headers={"Content-Disposition": f"attachment; filename={name}.{fmt}"})


@bp.route("/search.json")
@login_required
@require(P.ASSET_VIEW)
def search_json():
    """Type-ahead asset picker (FR-07)."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])
    stmt = scope_assets(select(Asset)).where(or_search([Asset.tag, Asset.name, Asset.serial_no, Asset.computer_name], q))
    rows = db.session.execute(stmt.order_by(func.lower(Asset.tag)).limit(20)).scalars().all()
    return jsonify([{"id": a.id, "tag": a.tag, "name": a.name, "status": a.status_label,
                     "url": url_for("assets.detail", asset_id=a.id)} for a in rows])


# ----------------------------------------------------------------------------- detail

@bp.route("/<int:asset_id>")
@login_required
@require(P.ASSET_VIEW)
def detail(asset_id):
    asset = get_visible_asset(asset_id)
    events = asset.events.limit(200).all()
    latest_move = next((e for e in events if e.event_type in (EventType.MOVED.value, EventType.CORRECTION.value)), None)
    history = []
    if can(P.AUDIT_VIEW):
        history = db.session.execute(select(AuditEntry).where(AuditEntry.entity_type == "asset",
                                                              AuditEntry.entity_id == str(asset.id))
                                     .order_by(AuditEntry.id.desc()).limit(200)).scalars().all()
    actions = svc.available_actions(asset, can)
    dup_serials = svc.duplicate_serials(asset.serial_no, asset.make_id, asset.model_id, asset.id) \
        if can(P.ASSET_EDIT_TECH) else []
    from ..models import Disposal, Ticket, Transfer, WorkOrder
    from ..services import attachments as att_svc
    from ..services import incidents as inc_svc
    from ..services.tickets import ACTIVE as ACTIVE_TICKETS
    extra = dict(
        safety_flags=inc_svc.open_safety_flags(asset),
        open_tickets=db.session.execute(select(Ticket).where(Ticket.asset_id == asset.id, Ticket.status.in_(ACTIVE_TICKETS))
                                        .order_by(Ticket.id.desc())).scalars().all(),
        work_orders=db.session.execute(select(WorkOrder).where(WorkOrder.asset_id == asset.id)
                                       .order_by(WorkOrder.due_date.desc()).limit(10)).scalars().all()
        if can(P.SERVICE_VIEW) or can(P.PM_MANAGE) else [],
        pending_transfer=db.session.execute(select(Transfer).where(Transfer.asset_id == asset.id, Transfer.status == "pending")).scalar(),
        open_disposal=db.session.execute(select(Disposal).where(Disposal.asset_id == asset.id,
                                                                Disposal.status.in_(["requested", "approved"]))).scalar(),
        attachments=att_svc.for_entity("asset", asset.id), att_kinds=att_svc.KINDS,
        departments=master_svc.options("department"), locations=master_svc.options("location"),
        book_value=None, meters=[], bom=[], documents=[], bom_parts=[], doc_kinds={})
    from ..services import hierarchy
    from ..services.swaps import active_for
    extra["active_swap"] = active_for(asset)
    from ..services.telemetry import latest_by_metric
    extra["telemetry"] = latest_by_metric(asset) if can(P.SERVICE_VIEW) else []
    extra["documents"] = hierarchy.documents_for(asset)
    from ..models import DOC_KINDS
    extra["doc_kinds"] = DOC_KINDS
    if can(P.STOCK_VIEW) or can(P.PM_MANAGE):
        extra["bom"] = hierarchy.bom_for(asset)
        if can(P.PM_MANAGE) or can(P.STOCK_MANAGE):
            from ..services.stock import options_parts
            extra["bom_parts"] = options_parts()
    if can(P.SERVICE_VIEW) or can(P.METER_LOG):
        from ..services.meters import meters_for
        extra["meters"] = meters_for(asset)
    if can(P.FINANCE_VIEW):
        from ..services.depreciation import current_book_value
        extra["book_value"] = current_book_value(asset)
    return render_template("assets/detail.html", **extra, asset=asset, events=events, latest_move=latest_move,
                           hidden=hidden_fields(), history=history, actions=actions, sections=SECTIONS,
                           labels=svc.FIELD_LABELS, editable=bool(editable_fields()) and asset.status != "disposed",
                           move_options=form_options(asset) if can(P.ASSET_MOVE) else None,
                           scanned=request.args.get("scanned") == "1", dup_serials=dup_serials,
                           value_of=_display_value)


def _display_value(asset: Asset, field: str):
    if field in FK_KIND:
        rel = field[:-3]
        obj = getattr(asset, rel)
        if obj is None:
            return ""
        return obj.full_name if hasattr(obj, "full_name") else obj.name
    v = getattr(asset, field)
    if field in svc.DATE_FIELDS:
        return fmt_date(v)
    if field == "cost" and v is not None:
        from ..utils import fmt_money
        return fmt_money(v)
    return v if v is not None else ""


# ----------------------------------------------------------------------------- create / edit

def _form_data(fields) -> dict:
    return {f: request.form.get(f, "") for f in fields if f in request.form}


@bp.route("/new", methods=["GET", "POST"])
@login_required
@require(P.ASSET_CREATE)
def create():
    warnings, errors, data = [], {}, {}
    if request.method == "POST":
        data = _form_data(svc.CREATE_FIELDS)
        try:
            asset, warnings = svc.create(data, user_id=current_user.id,
                                         confirm_warnings=request.form.get("confirm_warnings") == "1")
            db.session.commit()
            flash(f"Asset {asset.tag} registered.", "success")
            if request.form.get("print_label") == "1" and can(P.LABELS_PRINT):
                return redirect(url_for("assets.labels", ids=asset.id))
            return redirect(url_for("assets.detail", asset_id=asset.id))
        except svc.AssetError as e:
            db.session.rollback()
            errors = e.errors
            if "__warning__" in errors:
                warnings = [errors.pop("__warning__")]
    return render_template("assets/form.html", asset=None, data=data, errors=errors, warnings=warnings,
                           sections=SECTIONS, labels=svc.FIELD_LABELS, opts=form_options(),
                           editable=set(svc.CREATE_FIELDS), hidden=hidden_fields(), fk=FK_KIND, textarea=TEXTAREA,
                           date_fields=svc.DATE_FIELDS, criticalities=[c.value for c in Criticality])


@bp.route("/<int:asset_id>/edit", methods=["GET", "POST"])
@login_required
def edit(asset_id):
    asset = get_visible_asset(asset_id)
    allowed = editable_fields() - hidden_fields()
    if not allowed:
        refuse("no editable fields for role", asset_id=asset_id)
    warnings, errors, data = [], {}, {}
    if request.method == "POST":
        data = _form_data(allowed)
        try:
            if int(request.form.get("version", 0)) != asset.version:
                raise svc.AssetError("Someone else changed this asset while you were editing. "
                                     "Your changes were not saved; review the current values and try again.")
            changed, warnings = svc.update(asset, data, allowed=allowed,
                                           confirm_warnings=request.form.get("confirm_warnings") == "1")
            db.session.commit()
            flash(f"Saved {len(changed)} change(s)." if changed else "No changes.", "success")
            return redirect(url_for("assets.detail", asset_id=asset.id))
        except svc.AssetError as e:
            db.session.rollback()
            errors = e.errors
            if "__warning__" in errors:
                warnings = [errors.pop("__warning__")]
    return render_template("assets/form.html", asset=asset, data=data, errors=errors, warnings=warnings,
                           sections=SECTIONS, labels=svc.FIELD_LABELS, opts=form_options(asset), editable=allowed,
                           hidden=hidden_fields(), fk=FK_KIND, textarea=TEXTAREA, date_fields=svc.DATE_FIELDS,
                           criticalities=[c.value for c in Criticality])


# ----------------------------------------------------------------------------- actions

@bp.route("/<int:asset_id>/move", methods=["POST"])
@login_required
@require(P.ASSET_MOVE)
def move(asset_id):
    asset = get_visible_asset(asset_id)
    try:
        dept = request.form.get("department_id") or None
        loc = request.form.get("location_id") or None
        svc.move(asset, department_id=int(dept) if dept else None, location_id=int(loc) if loc else None,
                 person=(request.form.get("person") or "").strip() or None,
                 note=(request.form.get("note") or "").strip() or None)
        db.session.commit()
        flash(f"Moved. Status is now {asset.status_label}.", "success")
    except (svc.AssetError, ValueError) as e:
        db.session.rollback()
        flash(f"Not moved: {e}", "error")
    return redirect(url_for("assets.detail", asset_id=asset_id))


@bp.route("/<int:asset_id>/structure/<action>", methods=["POST"])
@login_required
def structure(asset_id, action):
    """EAMS FR-1.3: components, recommended spares BOM and document links."""
    from ..services import hierarchy
    from ..models import BomLine, DocumentLink
    asset = get_visible_asset(asset_id)
    f = request.form
    perm = {"install": P.ASSET_EDIT_TECH, "remove": P.ASSET_EDIT_TECH, "doc_add": P.ASSET_EDIT_TECH,
            "doc_retire": P.ASSET_EDIT_TECH}.get(action)
    if action in ("bom_add", "bom_remove"):
        if not (can(P.PM_MANAGE) or can(P.STOCK_MANAGE)):
            refuse("bom edit", asset_id=asset_id)
    elif perm is None:
        abort(404)
    elif not can(perm):
        refuse("structure " + action, asset_id=asset_id)
    scope = {"model_id": asset.model_id} if f.get("scope") == "model" and asset.model_id else {"asset_id": asset.id}
    try:
        if action == "install":
            parent = svc.find_by_code(f.get("parent_tag", ""))
            if parent is None or not can_see_asset(parent):
                raise svc.AssetError("Parent asset tag not found.")
            hierarchy.set_parent(asset, parent, note=f.get("note", ""))
        elif action == "remove":
            hierarchy.set_parent(asset, None, note=f.get("note", ""))
        elif action == "bom_add":
            hierarchy.add_bom(part_id=f.get("part_id"), qty=f.get("qty"), note=f.get("note", ""), **scope)
        elif action == "bom_remove":
            line = db.session.get(BomLine, int(f.get("line_id") or 0))
            if line is None or not (line.asset_id == asset.id or (line.model_id and line.model_id == asset.model_id)):
                abort(404)
            db.session.delete(line)
        elif action == "doc_add":
            hierarchy.add_document(kind=f.get("kind", ""), title=f.get("title", ""), url=f.get("url", ""),
                                   revision=f.get("revision", ""), user_id=current_user.id, **scope)
        elif action == "doc_retire":
            doc = db.session.get(DocumentLink, int(f.get("doc_id") or 0))
            if doc is None or not (doc.asset_id == asset.id or (doc.model_id and doc.model_id == asset.model_id)):
                abort(404)
            hierarchy.retire_document(doc)
        db.session.commit()
        flash("Saved.", "success")
    except svc.AssetError as e:
        db.session.rollback()
        flash(str(e), "error")
    return redirect(url_for("assets.detail", asset_id=asset.id) + "#structure")


@bp.route("/<int:asset_id>/status", methods=["POST"])
@login_required
def change_status(asset_id):
    asset = get_visible_asset(asset_id)
    action = svc.STATUS_ACTIONS.get(request.form.get("action", ""))
    if action is None or not can(action.permission):
        refuse("status action not allowed", asset_id=asset_id, action=request.form.get("action"))
    try:
        svc.change_status(asset, action.key, note=request.form.get("note", ""))
        db.session.commit()
        flash(f"{action.label}: done. Status is now {asset.status_label}.", "success")
    except svc.AssetError as e:
        db.session.rollback()
        flash(f"Not changed: {e}", "error")
    return redirect(url_for("assets.detail", asset_id=asset_id))


@bp.route("/<int:asset_id>/seen", methods=["POST"])
@login_required
@require(P.ASSET_LOCATION)
def seen(asset_id):
    asset = get_visible_asset(asset_id)
    try:
        svc.record_sighting(asset, where=request.form.get("where", ""), condition=request.form.get("condition"),
                            user_id=current_user.id)
        db.session.commit()
        flash("Location recorded. Thank you.", "success")
        if request.form.get("condition") == "Not working":
            flash("If it is faulty, tell Biomedical / IT so a repair can be raised.", "warning")
    except svc.AssetError as e:
        db.session.rollback()
        flash(f"Not saved: {e}", "error")
    return redirect(url_for("assets.detail", asset_id=asset_id))


@bp.route("/events/<int:event_id>/correct", methods=["POST"])
@login_required
@require(P.ASSET_MOVE)
def correct(event_id):
    ev = db.session.get(AssetEvent, event_id)
    if ev is None:
        abort(404)
    get_visible_asset(ev.asset_id)
    try:
        svc.correct_move(ev, note=request.form.get("note", ""))
        audit.log("asset.move_corrected", entity=ev.asset, summary=f"Reversed move #{ev.id}",
                  context={"event_id": ev.id})
        db.session.commit()
        flash("The wrong move was reversed with a correcting entry.", "success")
    except svc.AssetError as e:
        db.session.rollback()
        flash(f"Not corrected: {e}", "error")
    return redirect(url_for("assets.detail", asset_id=ev.asset_id))


# ----------------------------------------------------------------------------- labels

@bp.route("/labels")
@login_required
@require(P.LABELS_PRINT)
def labels():
    """75 x 25 mm labels with hospital name, tag, QR and Code 128 (FR-16).
    ?ids=1,2,3 for chosen assets, otherwise the current list filters."""
    import barcode
    import segno
    from barcode.writer import SVGWriter

    ids = [int(x) for x in request.args.get("ids", "").split(",") if x.strip().isdigit()]
    stmt = filtered_query()
    if ids:
        stmt = scope_assets(select(Asset)).where(Asset.id.in_(ids)).order_by(Asset.tag)
    assets = db.session.execute(stmt.limit(501)).unique().scalars().all()
    if len(assets) > 500:
        flash("At most 500 labels at a time. Narrow the filter.", "error")
        return redirect(url_for("assets.index", **request.args))
    base = settings.get("portal_base_url").rstrip("/")
    items = []
    for a in assets:
        payload = f"{base}/scan?q={quote(a.tag, safe='')}" if base else a.tag
        qr = segno.make(payload, error="m", micro=False).svg_data_uri(border=1, scale=2)
        svg = barcode.get("code128", a.tag, writer=SVGWriter()).render(
            {"module_height": 7, "module_width": 0.22, "font_size": 0, "text_distance": 1, "quiet_zone": 1,
             "write_text": False})
        items.append({"asset": a, "qr": qr, "barcode": "data:image/svg+xml;base64," + base64.b64encode(svg).decode()})
    audit.log("label.print", entity_type="asset", summary=f"{len(items)} label(s)",
              context={"asset_ids": [a.id for a in assets][:500]})
    db.session.commit()
    return render_template("labels/sheet.html", items=items, short_name=settings.get("label_short_name"),
                           no_base=not base)
