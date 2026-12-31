"""FR-13 PM, calibration and electrical-safety plans.

Work orders are created automatically 30 days before the due date. Completing one records
checklist results, engineer, certificate and pass/fail, then sets the next due date. A failed
calibration or safety check puts the asset Out of service and opens a ticket."""
from __future__ import annotations

import time
from datetime import date, timedelta

from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetStatus, EventType, MaintenancePlan, PlanType, Priority, Setting, WorkOrder)
from . import tickets as ticket_svc
from .common import RuleError, add_months, event, next_number, set_status, today

HORIZON_DAYS = 30
EXCLUDED = (AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value,
            AssetStatus.PENDING_COMMISSIONING.value)  # PM starts once commissioned


def advance(plan: MaintenancePlan, d: date) -> date:
    if plan.frequency_unit == "days":
        return d + timedelta(days=plan.frequency_value)
    return add_months(d, plan.frequency_value)


def plan_assets(plan: MaintenancePlan) -> list[Asset]:
    stmt = select(Asset).where(Asset.status.notin_(EXCLUDED))
    if plan.asset_id:
        stmt = stmt.where(Asset.id == plan.asset_id)
    elif plan.model_id:
        stmt = stmt.where(Asset.model_id == plan.model_id)
    else:
        return []
    return list(db.session.execute(stmt).scalars())


def generate(on: date | None = None) -> int:
    """Create work orders due within the horizon. Safe to run repeatedly."""
    on = on or today()
    horizon = on + timedelta(days=HORIZON_DAYS)
    created = 0
    open_pairs = set(db.session.execute(select(WorkOrder.plan_id, WorkOrder.asset_id)
                                        .where(WorkOrder.status == "open")).all())
    last_next = dict(((p, a), nd) for p, a, nd in db.session.execute(
        select(WorkOrder.plan_id, WorkOrder.asset_id, func.max(WorkOrder.next_due))
        .where(WorkOrder.status == "done").group_by(WorkOrder.plan_id, WorkOrder.asset_id)))
    for plan in db.session.execute(select(MaintenancePlan).where(MaintenancePlan.active.is_(True))).scalars():
        for asset in plan_assets(plan):
            key = (plan.id, asset.id)
            if key in open_pairs:
                continue
            due = last_next.get(key) or plan.start_date
            if due <= horizon:
                db.session.add(WorkOrder(number=next_number(WorkOrder, "WO"), plan_id=plan.id, asset_id=asset.id,
                                         plan_type=plan.plan_type, due_date=due, status="open"))
                db.session.flush()
                open_pairs.add(key)
                created += 1
    return created


def maybe_generate(min_interval_s: int = 600) -> None:
    """Run generation at most every 10 minutes, from page views (the daily CLI job is the main trigger)."""
    row = db.session.get(Setting, "pm_last_generated")
    now = time.time()
    if row is not None and row.value and now - float(row.value) < min_interval_s:
        return
    generate()
    if row is None:
        db.session.add(Setting(key="pm_last_generated", value=str(now)))
    else:
        row.value = str(now)
    db.session.commit()


def complete(wo: WorkOrder, *, results: dict[str, str], certificate_no: str | None, engineer_name: str | None,
             completed_on: date, notes: str | None, user_id: int | None) -> WorkOrder | None:
    if wo.status != "open":
        raise RuleError("This work order is already closed.")
    if wo.asset.status == AssetStatus.DISPOSED.value:
        raise RuleError("Disposed assets cannot be serviced.")
    checklist = wo.plan.checklist or []
    missing = [c for c in checklist if results.get(c) not in ("pass", "fail", "na")]
    if missing:
        raise RuleError("Record a result for every checklist item: " + ", ".join(missing[:3]))
    if completed_on > today():
        raise RuleError("Completion date cannot be in the future.")
    if wo.plan_type in (PlanType.CALIBRATION.value, PlanType.SAFETY.value) and not (certificate_no or "").strip():
        raise RuleError("Enter the certificate / report number for calibration and safety checks.")
    outcome = "fail" if any(v == "fail" for v in results.values()) else "pass"
    wo.results = {c: results[c] for c in checklist}
    wo.outcome = outcome
    wo.certificate_no = (certificate_no or "").strip() or None
    wo.engineer_name = (engineer_name or "").strip() or None
    wo.completed_on = completed_on
    wo.completed_by_id = user_id
    wo.notes = (notes or "").strip() or None
    wo.status = "done"
    from .stock import release_for
    release_for(work_order=wo)
    wo.next_due = advance(wo.plan, completed_on)
    asset = wo.asset
    event(asset, EventType.WORK_ORDER, note=f"{wo.number} {wo.type_label}: {outcome.upper()}"
          + (f", certificate {wo.certificate_no}" if wo.certificate_no else "") + f"; next due {wo.next_due:%d-%m-%Y}")
    if outcome == "fail":
        if wo.plan_type in (PlanType.CALIBRATION.value, PlanType.SAFETY.value) and \
                asset.status not in (AssetStatus.MISSING.value, AssetStatus.CONDEMNED.value):
            set_status(asset, AssetStatus.OUT_OF_SERVICE, EventType.WORK_ORDER,
                       f"Failed {wo.type_label.lower()} ({wo.number})")
        ticket_svc.create(asset, problem=f"Failed {wo.type_label.lower()} {wo.number}: "
                          + ", ".join(c for c, v in results.items() if v == "fail"),
                          priority=Priority.HIGH.value, user_id=user_id, source="pm_fail", work_order_id=wo.id)
    db.session.flush()
    generate()
    return wo


def overdue_count(asset_filter=None) -> int:
    stmt = select(func.count()).select_from(WorkOrder).where(WorkOrder.status == "open", WorkOrder.due_date < today())
    if asset_filter is not None:
        stmt = stmt.where(WorkOrder.asset_id.in_(asset_filter))
    return db.session.execute(stmt).scalar_one()
