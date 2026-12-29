"""FR-25 privacy notice and data-subject request register."""
from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import select

from ..extensions import db
from ..models import PrivacyRequest, PrivacyRequestStatus, PrivacyRequestType
from ..models.mixins import utcnow
from ..security import P, require
from ..services import audit, settings
from ..services import privacy as svc
from ._helpers import paginate

bp = Blueprint("privacy", __name__, url_prefix="/privacy")


@bp.route("/")
@login_required
def notice():
    return render_template("privacy/notice.html", contact=settings.get("data_contact"),
                           retention=settings.get("retention_policy"))


@bp.route("/requests")
@login_required
@require(P.PRIVACY_MANAGE)
def requests_list():
    page = paginate(select(PrivacyRequest).order_by(PrivacyRequest.id.desc()))
    return render_template("privacy/requests.html", page=page, types=list(PrivacyRequestType))


@bp.route("/requests/new", methods=["POST"])
@login_required
@require(P.PRIVACY_MANAGE)
def request_new():
    f = request.form
    rtype = f.get("request_type")
    requester, subject = " ".join(f.get("requester_name", "").split()), " ".join(f.get("subject_name", "").split())
    if rtype not in {t.value for t in PrivacyRequestType} or len(requester) < 2 or len(subject) < 3:
        flash("Fill the request type, who asked, and whose data (at least 3 characters).", "error")
        return redirect(url_for("privacy.requests_list"))
    pr = PrivacyRequest(request_type=rtype, requester_name=requester, subject_name=subject,
                        details=f.get("details", "").strip() or None, received_by_id=current_user.id)
    db.session.add(pr)
    db.session.commit()
    return redirect(url_for("privacy.request_detail", req_id=pr.id))


@bp.route("/requests/<int:req_id>", methods=["GET", "POST"])
@login_required
@require(P.PRIVACY_MANAGE)
def request_detail(req_id):
    pr = db.session.get(PrivacyRequest, req_id)
    if pr is None:
        abort(404)
    hits = svc.find(pr.subject_name)
    if request.method == "POST" and pr.status == PrivacyRequestStatus.OPEN.value:
        action = request.form.get("action")
        outcome = request.form.get("outcome", "").strip()
        if action == "erase" and pr.request_type == PrivacyRequestType.ERASE.value:
            n, notes = svc.erase(pr.subject_name)
            pr.records_affected = n
            pr.outcome = (outcome + "\n" if outcome else "") + f"Erased in {n} record(s)." + \
                ("\n" + "\n".join(notes) if notes else "")
            pr.status = PrivacyRequestStatus.COMPLETED.value
            audit.log("privacy.erase", entity=pr, summary=f"Request #{pr.id}: {n} record(s)")
        elif action in ("complete", "reject"):
            if len(outcome) < 3:
                flash("Write the outcome (what was given, corrected, or why it was refused).", "error")
                return redirect(url_for("privacy.request_detail", req_id=pr.id))
            pr.outcome = outcome
            pr.records_affected = len(hits)
            pr.status = PrivacyRequestStatus.COMPLETED.value if action == "complete" else PrivacyRequestStatus.REJECTED.value
        else:
            abort(400)
        pr.handled_by_id, pr.handled_at = current_user.id, utcnow()
        db.session.commit()
        for n in (pr.outcome or "").splitlines():
            if "disable it first" in n:
                flash(n, "warning")
        flash("Request closed and recorded.", "success")
        return redirect(url_for("privacy.request_detail", req_id=pr.id))
    return render_template("privacy/request_detail.html", pr=pr, hits=hits)
