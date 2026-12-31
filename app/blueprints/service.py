"""Phase 2 screens: tickets (FR-12), PM plans and work orders (FR-13), contracts (FR-14),
incidents and recalls (FR-15)."""
from __future__ import annotations

from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func, select

from ..extensions import db
from ..models import (UNIT_ACTIONS, Asset, AssetModel, Contract, ContractVisit, Incident, IncidentAsset, IncidentKind,
                      MaintenancePlan, PlanType, Priority, Supplier, Ticket, TicketStatus, User, WorkOrder)
from ..security import P, can, can_see_asset, or_search, refuse, require, scope_assets
from ..services import assets as asset_svc
from ..services import attachments as att_svc
from ..services import audit
from ..services import incidents as inc_svc
from ..services import masters as master_svc
from ..services import pm as pm_svc
from ..services import tickets as ticket_svc
from ..services.common import RuleError, today
from ..services.control import contract_visit_status
from ._helpers import paginate

from .stock import spares_context  # noqa: E402
from ..models import FAILURE_CODE_KINDS, METER_KINDS, PLAN_TRIGGERS, FailureCode, OotInvestigation  # noqa: E402
from ..services import sla as sla_svc  # noqa: E402


def codes_for(kind: str, asset) -> list:
    """Active failure codes of a kind, for this asset's class (or any class)."""
    cls = asset.category.asset_class if asset is not None and asset.category else None
    stmt = select(FailureCode).where(FailureCode.kind == kind, FailureCode.active.is_(True))
    return [c for c in db.session.execute(stmt.order_by(FailureCode.code)).scalars()
            if not c.asset_class or c.asset_class == cls]

bp = Blueprint("service", __name__)


def _date(v, default=None):
    if not v:
        return default
    try:
        return asset_svc.parse_date(v)
    except ValueError:
        raise RuleError(f"'{v}' is not a date.") from None


def _asset_or_403(asset_id) -> Asset:
    a = db.session.get(Asset, asset_id) if asset_id else None
    if a is None:
        abort(404)
    if not can_see_asset(a):
        refuse("asset outside user's scope", asset_id=asset_id)
    return a


def _visible():
    return scope_assets(select(Asset.id)).scalar_subquery()


# ============================================================================ tickets (FR-12)

@bp.route("/tickets")
@login_required
def tickets():
    if not (can(P.SERVICE_VIEW) or can(P.TICKET_CREATE)):
        refuse("tickets")
    stmt = select(Ticket).join(Asset, Asset.id == Ticket.asset_id).where(Ticket.asset_id.in_(_visible()))
    if not can(P.SERVICE_VIEW):  # floor staff: only their own reports
        stmt = stmt.where(Ticket.reported_by_id == current_user.id)
    sla_svc.maybe_sweep()
    show = request.args.get("show", "active")
    if show == "active":
        stmt = stmt.where(Ticket.status.in_(ticket_svc.ACTIVE))
    elif show == "approve":
        stmt = stmt.where(Ticket.approved_at.is_(None), Ticket.status.notin_([TicketStatus.CLOSED.value]))
    elif show == "qa":
        stmt = stmt.where(Ticket.status == TicketStatus.RESOLVED.value)
    elif show == "close":
        stmt = stmt.where(Ticket.status.in_([TicketStatus.RESOLVED.value, TicketStatus.QA_VERIFIED.value]))
    elif show == "breached":
        stmt = stmt.where(Ticket.status.in_(ticket_svc.ACTIVE), Ticket.escalation_level > 0)
    elif show == "mine":
        stmt = stmt.where(Ticket.assigned_to_id == current_user.id, Ticket.status.in_(ticket_svc.ACTIVE))
    elif show == "confirm":
        stmt = stmt.where(Ticket.status.in_([TicketStatus.RESOLVED.value, TicketStatus.QA_VERIFIED.value]),
                          Ticket.reported_by_id == current_user.id, Ticket.reporter_confirmed.is_(False))
    if q := request.args.get("q", "").strip():
        stmt = stmt.where(or_search([Ticket.number, Asset.tag, Asset.name, Ticket.problem], q))
    if (pr := request.args.get("priority")) in {p.value for p in Priority}:
        stmt = stmt.where(Ticket.priority == pr)
    page = paginate(stmt.order_by(Ticket.opened_at.desc()))
    return render_template("service/tickets.html", page=page, show=show, q=q, fmt=ticket_svc.fmt_minutes,
                           priorities=list(Priority), sla=sla_svc)


@bp.route("/assets/<int:asset_id>/report-fault", methods=["GET", "POST"])
@login_required
@require(P.TICKET_CREATE)
def report_fault(asset_id):
    """FR-17: from a scan to a reported fault in under a minute."""
    a = _asset_or_403(asset_id)
    if request.method == "POST":
        try:
            t = ticket_svc.create(a, problem=request.form.get("problem", ""), priority=request.form.get("priority", "medium"),
                                  user_id=current_user.id, source="scan" if request.form.get("scanned") else "manual",
                                  symptom_id=request.form.get("symptom_id"))
            photo = request.files.get("photo")
            if photo and photo.filename:
                att_svc.save(photo, entity_type="ticket", entity_id=t.id, kind="photo", user_id=current_user.id)
            db.session.commit()
            flash(f"Fault reported as {t.number}. Biomedical / IT have been notified on their ticket list.", "success")
            return redirect(url_for("service.ticket", ticket_id=t.id))
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
    return render_template("service/report_fault.html", asset=a, priorities=list(Priority),
                           scanned=request.args.get("scanned"), symptoms=codes_for("symptom", a))


@bp.route("/tickets/<int:ticket_id>", methods=["GET", "POST"])
@login_required
def ticket(ticket_id):
    t = db.session.get(Ticket, ticket_id)
    if t is None:
        abort(404)
    if not can_see_asset(t.asset) or not (can(P.SERVICE_VIEW) or t.reported_by_id == current_user.id):
        refuse("ticket outside scope", ticket_id=ticket_id)
    if request.method == "POST":
        action = request.form.get("action")
        f = request.form
        gates = {"assign": P.TICKET_MANAGE, "start": P.TICKET_MANAGE, "wait": P.TICKET_MANAGE,
                 "resolve": P.TICKET_MANAGE, "approve": P.TICKET_APPROVE, "reject": P.TICKET_APPROVE,
                 "close": P.TICKET_APPROVE, "qa_pass": P.QA_VERIFY, "qa_fail": P.QA_VERIFY}
        if action in gates and not can(gates[action]):
            refuse("ticket action " + action, ticket_id=ticket_id)
        if action == "rca" and not (can(P.TICKET_MANAGE) or can(P.QA_VERIFY)):
            refuse("ticket rca", ticket_id=ticket_id)
        try:
            if action == "approve":
                ticket_svc.approve(t, user=current_user, note=f.get("note"))
            elif action == "reject":
                ticket_svc.reject(t, user=current_user, note=f.get("note", ""))
            elif action == "assign":
                eng = f.get("engineer_id")
                ticket_svc.assign(t, engineer_id=int(eng) if eng else None, vendor=f.get("vendor"))
            elif action == "start":
                ticket_svc.start(t)
            elif action == "wait":
                ticket_svc.wait(t, f.get("note", "").strip() or "spare / vendor")
            elif action == "resolve":
                ticket_svc.resolve(t, work_done=f.get("work_done", ""), parts=f.get("parts"), cost=f.get("cost"),
                                   user_id=current_user.id, failure_mode_id=f.get("failure_mode_id"),
                                   cause_id=f.get("cause_id"), remedy_id=f.get("remedy_id"),
                                   labour_minutes=f.get("labour_minutes"))
            elif action in ("qa_pass", "qa_fail"):
                ticket_svc.qa_verify(t, user=current_user, passed=action == "qa_pass", note=f.get("note", ""))
            elif action in ("confirm", "reopen"):
                ticket_svc.confirm(t, user=current_user, satisfied=action == "confirm", note=f.get("note", ""))
            elif action == "close":
                ticket_svc.close(t, user=current_user, note=f.get("note"))
            elif action == "rca":
                ticket_svc.save_rca(t, failure_mode_id=f.get("failure_mode_id"), cause_id=f.get("cause_id"),
                                    remedy_id=f.get("remedy_id"), five_whys=[f.get(f"why{i}", "") for i in range(1, 6)],
                                    fishbone={k: f.get(f"fb_{k}", "") for k in ticket_svc.FISHBONE},
                                    capa_reference=f.get("capa_reference"), incident_id=f.get("incident_id"))
            else:
                abort(400)
            db.session.commit()
            flash("Work order updated.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("service.ticket", ticket_id=t.id))
    engineers = ticket_svc.engineers_for(t.asset)
    return render_template("service/ticket.html", t=t, engineers=engineers,
                           skill_gaps={e.id: ticket_svc.missing_skills(e, t.asset) for e in engineers},
                           fmt=ticket_svc.fmt_minutes, attachments=att_svc.for_entity("ticket", t.id),
                           signoffs=ticket_svc.signoffs(t), qa_required=ticket_svc.qa_required(t),
                           closable=ticket_svc.closable(t), custodian=ticket_svc._is_custodian(t, current_user),
                           response=sla_svc.response_clock(t), resolution=sla_svc.resolution_clock(t),
                           codes={k: codes_for(k, t.asset) for k in FAILURE_CODE_KINDS}, fishbone=ticket_svc.FISHBONE,
                           incidents=db.session.execute(select(Incident).order_by(Incident.id.desc()).limit(100)).scalars().all(),
                           **spares_context(ticket=t))


# ============================================================================ PM / calibration (FR-13)

@bp.route("/pm")
@login_required
def work_orders():
    if not (can(P.SERVICE_VIEW) or can(P.PM_MANAGE)):
        refuse("work orders")
    pm_svc.maybe_generate()
    stmt = select(WorkOrder).join(Asset, Asset.id == WorkOrder.asset_id).where(WorkOrder.asset_id.in_(_visible()))
    show = request.args.get("show", "open")
    t = today()
    if show == "open":
        stmt = stmt.where(WorkOrder.status == "open")
    elif show == "overdue":
        stmt = stmt.where(WorkOrder.status == "open", WorkOrder.due_date < t)
    elif show == "done":
        stmt = stmt.where(WorkOrder.status == "done")
    if (ty := request.args.get("type")) in {p.value for p in PlanType}:
        stmt = stmt.where(WorkOrder.plan_type == ty)
    if q := request.args.get("q", "").strip():
        stmt = stmt.where(or_search([WorkOrder.number, Asset.tag, Asset.name], q))
    order = WorkOrder.completed_on.desc() if show == "done" else WorkOrder.due_date
    page = paginate(stmt.order_by(order))
    overdue = pm_svc.overdue_count(_visible())
    return render_template("service/work_orders.html", page=page, show=show, q=q, today=t, overdue=overdue,
                           types=list(PlanType))


@bp.route("/pm/work-orders/<int:wo_id>", methods=["GET", "POST"])
@login_required
def work_order(wo_id):
    wo = db.session.get(WorkOrder, wo_id)
    if wo is None:
        abort(404)
    if not can_see_asset(wo.asset) or not (can(P.SERVICE_VIEW) or can(P.PM_MANAGE)):
        refuse("work order outside scope", wo_id=wo_id)
    if request.method == "POST":
        if not can(P.PM_MANAGE):
            refuse("complete work order", wo_id=wo_id)
        f = request.form
        results = {item: f.get(f"r{i}", "") for i, item in enumerate(wo.plan.checklist or [])}
        readings = {m["name"]: (f.get(f"m{i}_found"), f.get(f"m{i}_left"))
                    for i, m in enumerate(wo.plan.measurements or [])}
        photo_files = {item: request.files.get(f"p{i}") for i, item in enumerate(wo.plan.checklist or [])
                       if pm_svc.needs_photo(item)}
        photo_files = {k: v for k, v in photo_files.items() if v and v.filename}
        try:
            ref_kind = f.get("ref_kind", "external")
            pm_svc.complete(wo, results=results, certificate_no=f.get("certificate_no"),
                            engineer_name=f.get("engineer_name") or current_user.full_name,
                            completed_on=_date(f.get("completed_on"), today()),
                            notes=f.get("notes"), user_id=current_user.id, readings=readings,
                            reference_asset_id=(int(f["reference_asset_id"]) if ref_kind == "inhouse" and
                                                f.get("reference_asset_id", "").isdigit() else None),
                            reference_standard=f.get("reference_standard") if ref_kind == "external" else None,
                            reference_cert_no=f.get("reference_cert_no"),
                            reference_cert_expiry=_date(f.get("reference_cert_expiry")),
                            certificate_expires_on=_date(f.get("certificate_expires_on")),
                            meter_value=f.get("meter_value"), photos=set(photo_files),
                            labour_minutes=f.get("labour_minutes"))
            for item, file in photo_files.items():
                att = att_svc.save(file, entity_type="work_order", entity_id=wo.id, kind="photo", user_id=current_user.id)
                if not att.mime.startswith("image/"):
                    raise RuleError(f"The proof for '{pm_svc.step_label(item)}' must be a photo (JPG or PNG).")
            cert = request.files.get("certificate")
            if cert and cert.filename:
                att_svc.save(cert, entity_type="work_order", entity_id=wo.id, kind="certificate", user_id=current_user.id)
            db.session.commit()
            flash(f"{wo.number} recorded as {wo.outcome.upper()}. Next due {pm_svc.next_due_label(wo)}."
                  + (" The asset is now OUT OF SERVICE and a ticket was opened." if wo.outcome == "fail" and
                     wo.plan_type != "pm" else "")
                  + (" Out of tolerance as found: an OOT investigation was opened for QA review."
                     if wo.out_of_tolerance and wo.plan_type == "calibration" else ""),
                  "success" if wo.outcome == "pass" and not wo.out_of_tolerance else "warning")
            return redirect(url_for("service.work_order", wo_id=wo.id))
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
    from ..services import calibration as cal_svc
    standards = cal_svc.reference_candidates(exclude_id=wo.asset_id) if wo.status == "open" and \
        wo.plan_type != "pm" else []
    oot = db.session.execute(select(OotInvestigation).where(OotInvestigation.work_order_id == wo.id)).scalars().first()
    from ..services import meters as meter_svc
    return render_template("service/work_order.html", wo=wo, today=today(), standards=standards, oot=oot,
                           needs_photo=pm_svc.needs_photo, step_label=pm_svc.step_label,
                           next_due_label=pm_svc.next_due_label, meter_kinds=METER_KINDS,
                           meter_now=meter_svc.latest(wo.asset, wo.plan.meter) if wo.plan.uses_meter else None,
                           attachments=att_svc.for_entity("work_order", wo.id), **spares_context(work_order=wo))


@bp.route("/pm/plans")
@login_required
@require(P.PM_MANAGE)
def plans():
    page = paginate(select(MaintenancePlan).order_by(MaintenancePlan.active.desc(), MaintenancePlan.name))
    return render_template("service/plans.html", page=page)


@bp.route("/pm/plans/new", methods=["GET", "POST"])
@bp.route("/pm/plans/<int:plan_id>/edit", methods=["GET", "POST"])
@login_required
@require(P.PM_MANAGE)
def plan_edit(plan_id=None):
    plan = db.session.get(MaintenancePlan, plan_id) if plan_id else None
    if plan_id and plan is None:
        abort(404)
    if request.method == "POST":
        f = request.form
        try:
            target = f.get("target")
            asset_id = model_id = None
            if target == "asset":
                a = asset_svc.find_by_code(f.get("asset_tag", ""))
                if a is None or not can_see_asset(a):
                    raise RuleError("Asset tag not found.")
                asset_id = a.id
            else:
                model_id = int(f.get("model_id") or 0) or None
                if not model_id:
                    raise RuleError("Choose the model.")
            trigger = f.get("trigger", "calendar")
            if trigger not in PLAN_TRIGGERS:
                raise RuleError("Choose what triggers the work.")
            freq = int(f.get("frequency_value") or 0)
            if trigger != "meter" and (freq < 1 or f.get("frequency_unit") not in ("days", "months")):
                raise RuleError("Enter how often (a whole number of days or months).")
            meter = interval = None
            if trigger != "calendar":
                meter = f.get("meter")
                if meter not in METER_KINDS:
                    raise RuleError("Choose the meter (operating hours, cycles or km).")
                from ..services.meters import parse_value
                interval = parse_value(f.get("meter_interval"))
                if interval <= 0:
                    raise RuleError("Enter the meter interval, e.g. every 500 hours.")
            if f.get("plan_type") not in {p.value for p in PlanType}:
                raise RuleError("Choose the plan type.")
            checklist = [line.strip() for line in f.get("checklist", "").splitlines() if line.strip()]
            from ..services.calibration import parse_measurements
            measurements = parse_measurements(f.get("measurements", ""))
            if not checklist:
                raise RuleError("Enter at least one checklist item (one per line).")
            name = f.get("name", "").strip()
            if len(name) < 3:
                raise RuleError("Give the plan a name.")
            p = plan or MaintenancePlan()
            p.name, p.plan_type, p.asset_id, p.model_id = name, f["plan_type"], asset_id, model_id
            p.frequency_value, p.frequency_unit, p.checklist = freq or None, f.get("frequency_unit", "months"), checklist
            p.trigger, p.meter, p.meter_interval = trigger, meter, interval
            p.measurements = measurements or None
            p.team, p.agency = f.get("team", "biomedical"), f.get("agency", "").strip() or None
            p.start_date = _date(f.get("start_date"), today())
            p.active = f.get("active", "1") == "1"
            if plan is None:
                db.session.add(p)
            db.session.flush()
            n = pm_svc.generate()
            db.session.commit()
            flash(f"Plan saved. {n} work order(s) created for the next 30 days.", "success")
            return redirect(url_for("service.plans"))
        except (RuleError, ValueError) as e:
            db.session.rollback()
            flash(str(e) if isinstance(e, RuleError) else "Check the numbers entered.", "error")
    from ..services.calibration import format_measurements
    return render_template("service/plan_form.html", plan=plan, types=list(PlanType), models=master_svc.options("model"),
                           triggers=PLAN_TRIGGERS, meter_kinds=METER_KINDS,
                           today=today(), measurements_text=request.form.get("measurements") if request.method == "POST"
                           else format_measurements(plan.measurements if plan else None))


@bp.route("/assets/<int:asset_id>/meters", methods=["GET", "POST"])
@login_required
def meters(asset_id):
    """EAMS FR-4.1: log and review operating hours / cycles / km."""
    from ..services import meters as meter_svc
    a = _asset_or_403(asset_id)
    if request.method == "POST":
        if not can(P.METER_LOG):
            refuse("meter log", asset_id=asset_id)
        f = request.form
        try:
            r = meter_svc.record(a, f.get("meter", ""), f.get("value"), user_id=current_user.id,
                                 reset=f.get("reset") == "1", note=f.get("note"))
            pm_svc.generate()
            db.session.commit()
            flash(f"{r.meter_label}: {r.value.normalize():f} recorded.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(request.form.get("next") or url_for("service.meters", asset_id=a.id))
    return render_template("service/meters.html", asset=a, meters=meter_svc.meters_for(a), kinds=METER_KINDS,
                           rows=meter_svc.history(a, 200))


# ============================================================================ contracts (FR-14)

@bp.route("/contracts")
@login_required
@require(P.CONTRACT_VIEW)
def contracts():
    stmt = select(Contract)
    if q := request.args.get("q", "").strip():
        stmt = stmt.join(Supplier).where(or_search([Contract.number, Supplier.name], q))
    page = paginate(stmt.order_by(Contract.end_date))
    return render_template("service/contracts.html", page=page, q=q, status=contract_visit_status, today=today())


@bp.route("/contracts/new", methods=["GET", "POST"])
@bp.route("/contracts/<int:contract_id>/edit", methods=["GET", "POST"])
@login_required
@require(P.CONTRACT_MANAGE)
def contract_edit(contract_id=None):
    c = db.session.get(Contract, contract_id) if contract_id else None
    if contract_id and c is None:
        abort(404)
    if request.method == "POST":
        f = request.form
        try:
            number = f.get("number", "").strip()
            if not number:
                raise RuleError("Enter the contract number.")
            if db.session.execute(select(Contract.id).where(func.lower(Contract.number) == number.lower(),
                                                            Contract.id != (c.id if c else -1))).first():
                raise RuleError("That contract number already exists.")
            sup = db.session.get(Supplier, int(f.get("supplier_id") or 0))
            if sup is None:
                raise RuleError("Choose the supplier.")
            start, end = _date(f.get("start_date")), _date(f.get("end_date"))
            if not start or not end or end < start:
                raise RuleError("Enter valid start and end dates.")
            tags = [x.strip() for x in f.get("asset_tags", "").replace(",", "\n").splitlines() if x.strip()]
            assets, missing = [], []
            for tag in tags:
                a = asset_svc.find_by_code(tag)
                (assets.append(a) if a is not None and can_see_asset(a) else missing.append(tag))
            if missing:
                raise RuleError("Unknown asset tags: " + ", ".join(missing[:10]))
            obj = c or Contract()
            obj.number, obj.contract_type, obj.supplier_id = number, f.get("contract_type", "AMC"), sup.id
            obj.start_date, obj.end_date = start, end
            if can(P.FINANCE_VIEW):
                obj.value = asset_svc.parse_decimal(f.get("value")) if f.get("value") else None
            obj.visits_per_year = int(f.get("visits_per_year") or 0)
            obj.response_hours = int(f.get("response_hours")) if f.get("response_hours") else None
            obj.notes = f.get("notes", "").strip() or None
            obj.assets = assets
            if c is None:
                db.session.add(obj)
            db.session.flush()
            doc = request.files.get("document")
            if doc and doc.filename:
                att_svc.save(doc, entity_type="contract", entity_id=obj.id, kind="contract", user_id=current_user.id)
            db.session.commit()
            flash("Contract saved.", "success")
            return redirect(url_for("service.contract", contract_id=obj.id))
        except (RuleError, ValueError) as e:
            db.session.rollback()
            flash(str(e), "error")
    return render_template("service/contract_form.html", c=c, suppliers=master_svc.options("supplier"))


@bp.route("/contracts/<int:contract_id>", methods=["GET", "POST"])
@login_required
@require(P.CONTRACT_VIEW)
def contract(contract_id):
    c = db.session.get(Contract, contract_id)
    if c is None:
        abort(404)
    if request.method == "POST":
        if not can(P.CONTRACT_MANAGE):
            refuse("contract visit")
        try:
            d = _date(request.form.get("visit_date"))
            if not d or d > today():
                raise RuleError("Enter the visit date (not in the future).")
            db.session.add(ContractVisit(contract_id=c.id, visit_date=d, engineer=request.form.get("engineer", "").strip() or None,
                                         notes=request.form.get("notes", "").strip() or None, recorded_by_id=current_user.id))
            db.session.commit()
            flash("Visit recorded.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("service.contract", contract_id=c.id))
    visible = [a for a in c.assets if can_see_asset(a)]
    return render_template("service/contract.html", c=c, assets=visible, vs=contract_visit_status(c),
                           attachments=att_svc.for_entity("contract", c.id))


# ============================================================================ incidents and recalls (FR-15)

@bp.route("/incidents")
@login_required
@require(P.SERVICE_VIEW)
def incidents():
    stmt = select(Incident)
    show = request.args.get("show", "open")
    if show in ("open", "closed"):
        stmt = stmt.where(Incident.status == show)
    if (k := request.args.get("kind")) in {x.value for x in IncidentKind}:
        stmt = stmt.where(Incident.kind == k)
    page = paginate(stmt.order_by(Incident.id.desc()))
    return render_template("service/incidents.html", page=page, show=show, kinds=list(IncidentKind),
                           pending=inc_svc.pending)


@bp.route("/incidents/new", methods=["GET", "POST"])
@login_required
@require(P.INCIDENT_MANAGE)
def incident_new():
    if request.method == "POST":
        f = request.form
        try:
            inc = inc_svc.create(kind=f.get("kind"), title=f.get("title"), description=f.get("description"),
                                 severity=f.get("severity"), occurred_on=_date(f.get("occurred_on"), today()),
                                 reference=f.get("reference"), user_id=current_user.id,
                                 make_id=int(f.get("make_id") or 0) or None, model_id=int(f.get("model_id") or 0) or None,
                                 serial_from=f.get("serial_from"), serial_to=f.get("serial_to"))
            units = []
            if f.get("kind") == "recall":
                units = inc_svc.select_units(make_id=inc.make_id, model_id=inc.model_id, serial_from=inc.serial_from,
                                             serial_to=inc.serial_to)
            for tag in [x.strip() for x in f.get("asset_tags", "").replace(",", "\n").splitlines() if x.strip()]:
                a = asset_svc.find_by_code(tag)
                if a is None or not can_see_asset(a):
                    raise RuleError(f"Unknown asset tag {tag}.")
                units.append(a)
            n = inc_svc.add_units(inc, units, out_of_service=f.get("out_of_service") == "1")
            db.session.commit()
            flash(f"{inc.number} recorded with {n} affected unit(s).", "success")
            return redirect(url_for("service.incident", incident_id=inc.id))
        except (RuleError, ValueError) as e:
            db.session.rollback()
            flash(str(e), "error")
    return render_template("service/incident_form.html", kinds=list(IncidentKind), priorities=list(Priority),
                           makes=master_svc.options("make"), models=master_svc.options("model"), today=today(),
                           tag=request.args.get("tag", ""))


@bp.route("/incidents/preview-units")
@login_required
@require(P.INCIDENT_MANAGE)
def incident_preview():
    try:
        units = inc_svc.select_units(make_id=request.args.get("make_id", type=int),
                                     model_id=request.args.get("model_id", type=int),
                                     serial_from=request.args.get("serial_from"), serial_to=request.args.get("serial_to"))
    except RuleError as e:
        return {"error": str(e)}
    return {"count": len(units), "tags": [a.tag for a in units[:50]]}


@bp.route("/incidents/<int:incident_id>", methods=["GET", "POST"])
@login_required
@require(P.SERVICE_VIEW)
def incident(incident_id):
    inc = db.session.get(Incident, incident_id)
    if inc is None:
        abort(404)
    if request.method == "POST":
        if not can(P.INCIDENT_MANAGE):
            refuse("incident action", incident_id=incident_id)
        action = request.form.get("action")
        try:
            if action == "unit":
                unit = db.session.get(IncidentAsset, int(request.form.get("unit_id", 0)))
                if unit is None or unit.incident_id != inc.id or not can_see_asset(unit.asset):
                    abort(404)
                inc_svc.record_action(unit, action=request.form.get("unit_action", ""), note=request.form.get("note", ""),
                                      user_id=current_user.id)
            elif action == "add":
                units = []
                for tag in [x.strip() for x in request.form.get("asset_tags", "").replace(",", "\n").splitlines() if x.strip()]:
                    a = asset_svc.find_by_code(tag)
                    if a is None or not can_see_asset(a):
                        raise RuleError(f"Unknown asset tag {tag}.")
                    units.append(a)
                inc_svc.add_units(inc, units, out_of_service=request.form.get("out_of_service") == "1")
            elif action == "close":
                inc_svc.close(inc, user=current_user, root_cause=request.form.get("root_cause", ""),
                              corrective_action=request.form.get("corrective_action", ""))
            else:
                abort(400)
            db.session.commit()
            flash("Saved.", "success")
        except RuleError as e:
            db.session.rollback()
            flash(str(e), "error")
        return redirect(url_for("service.incident", incident_id=inc.id))
    units = [u for u in inc.units if can_see_asset(u.asset)]
    return render_template("service/incident.html", inc=inc, units=units, actions=UNIT_ACTIONS,
                           pending=inc_svc.pending(inc), final=inc_svc.FINAL_ACTIONS,
                           attachments=att_svc.for_entity("incident", inc.id))
