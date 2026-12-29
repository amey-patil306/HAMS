"""FR-23 import screens."""
from __future__ import annotations

from flask import Blueprint, Response, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import ImportAction, ImportBatch, ImportRow, ImportStatus
from ..security import P, can, require
from ..services import audit
from ..services import importer as svc
from ..services import masters as master_svc
from ..services.assets import FIELD_LABELS
from ._helpers import paginate

bp = Blueprint("imports", __name__, url_prefix="/imports")


def _batch(batch_id: int) -> ImportBatch:
    b = db.session.get(ImportBatch, batch_id)
    if b is None:
        abort(404)
    return b


@bp.route("/")
@login_required
@require(P.IMPORT_RUN)
def index():
    page = paginate(select(ImportBatch).order_by(ImportBatch.id.desc()))
    return render_template("imports/index.html", page=page)


@bp.route("/template.xlsx")
@login_required
@require(P.IMPORT_RUN)
def template():
    return Response(svc.template_workbook(),
                    mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=asset-import-template.xlsx"})


@bp.route("/upload", methods=["POST"])
@login_required
@require(P.IMPORT_RUN)
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        flash("Choose a file.", "error")
        return redirect(url_for("imports.index"))
    try:
        batch = svc.stage(f.filename, f.read(), user_id=current_user.id,
                          overwrite_blanks=request.form.get("overwrite_blanks") == "1")
        db.session.commit()
    except svc.ImportFileError as e:
        db.session.rollback()
        flash(f"Not imported: {e}", "error")
        return redirect(url_for("imports.index"))
    return redirect(url_for("imports.preview", batch_id=batch.id))


@bp.route("/<int:batch_id>")
@login_required
@require(P.IMPORT_RUN)
def preview(batch_id):
    batch = _batch(batch_id)
    unknown = []
    if batch.status == ImportStatus.PREVIEW.value:
        result = svc.analyse(batch)
        db.session.commit()
        unknown = result.unknown
    show = request.args.get("show", "")
    stmt = select(ImportRow).where(ImportRow.batch_id == batch.id)
    if show in {a.value for a in ImportAction}:
        stmt = stmt.where(ImportRow.action == show)
    page = paginate(stmt.order_by(ImportRow.line_no))
    targets = {}
    for u in unknown:
        kind = u.master_kind
        if u.column == "model":
            make_id = int(u.kind.split(":")[1])
            targets[u.kind] = [o for o in master_svc.options("model") if _model_make(o[0]) == make_id]
        elif u.column == "sub_category":
            parent = int(u.kind.split(":")[1])
            targets[u.kind] = [o for o in master_svc.options("category") if _cat_parent(o[0]) == parent]
        else:
            targets.setdefault(u.kind, master_svc.options(kind))
    return render_template("imports/preview.html", batch=batch, page=page, show=show, unknown=unknown,
                           targets=targets, may_create=can(P.MASTERS_MANAGE), labels=FIELD_LABELS)


def _model_make(model_id):
    m = db.session.get(master_svc.SPECS["model"].model, model_id)
    return m.make_id if m else None


def _cat_parent(cat_id):
    c = db.session.get(master_svc.SPECS["category"].model, cat_id)
    return c.parent_id if c else None


@bp.route("/<int:batch_id>/map", methods=["POST"])
@login_required
@require(P.IMPORT_RUN)
def map_values(batch_id):
    batch = _batch(batch_id)
    if batch.status != ImportStatus.PREVIEW.value:
        abort(400)
    result = svc.analyse(batch)
    choices = {k[4:]: v for k, v in request.form.items() if k.startswith("map:")}
    n = svc.save_mapping(batch, choices, result.unknown, may_create=can(P.MASTERS_MANAGE))
    svc.analyse(batch)
    audit.log("import.mapping", entity=batch, summary=f"{n} value(s) mapped")
    db.session.commit()
    flash(f"{n} value(s) mapped. These spellings will be recognised in future imports too.", "success")
    return redirect(url_for("imports.preview", batch_id=batch.id))


@bp.route("/<int:batch_id>/confirm", methods=["POST"])
@login_required
@require(P.IMPORT_RUN)
def confirm(batch_id):
    batch = _batch(batch_id)
    try:
        counts = svc.commit(batch, user_id=current_user.id)
        db.session.commit()
        flash(f"Import confirmed: {counts['added']} added, {counts['changed']} changed, "
              f"{counts['reject']} rejected (download the error file to fix them).", "success")
    except svc.ImportFileError as e:
        db.session.rollback()
        flash(str(e), "error")
    except Exception:
        db.session.rollback()
        raise
    return redirect(url_for("imports.preview", batch_id=batch.id))


@bp.route("/<int:batch_id>/cancel", methods=["POST"])
@login_required
@require(P.IMPORT_RUN)
def cancel(batch_id):
    batch = _batch(batch_id)
    if batch.status == ImportStatus.PREVIEW.value:
        batch.status = ImportStatus.CANCELLED.value
        audit.log("import.cancel", entity=batch)
        db.session.commit()
        flash("Import cancelled. Nothing was changed.", "info")
    return redirect(url_for("imports.index"))


@bp.route("/<int:batch_id>/errors.csv")
@login_required
@require(P.IMPORT_RUN)
def errors(batch_id):
    batch = _batch(batch_id)
    audit.log("export", entity=batch, summary="Import error file")
    db.session.commit()
    return Response(svc.error_file(batch), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=import-{batch.id}-errors.csv"})
