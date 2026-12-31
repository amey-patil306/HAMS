"""FR-13 PM, calibration and electrical-safety plans.

Work orders are created automatically 30 days before the due date. Completing one records
checklist results, numeric readings against tolerances, engineer, certificate and pass/fail, then
sets the next due date. A failed calibration or safety check puts the asset Out of service and opens a
ticket. Calibration control (reference standards, holds, OOT) lives in services/calibration.py."""
from __future__ import annotations

import time
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetStatus, EventType, MaintenancePlan, PlanType, Priority, Setting, WorkOrder)
from . import tickets as ticket_svc
from .common import RuleError, add_months, event, next_number, parse_minutes, set_status, today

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


PHOTO_TAG = "[photo]"


def needs_photo(item: str) -> bool:
    """FRS FR-4.2: a checklist step written as "[photo] ..." needs photo proof."""
    return item.strip().lower().startswith(PHOTO_TAG)


def step_label(item: str) -> str:
    return item.strip()[len(PHOTO_TAG):].strip() if needs_photo(item) else item


def schedule(plan: MaintenancePlan, asset: Asset, last: WorkOrder | None, on: date):
    """-> (due date or None, due meter reading or None, reason). Whichever trigger comes first wins."""
    from . import meters
    cal_due = None
    if plan.trigger in ("calendar", "either") and plan.frequency_value:
        cal_due = advance(plan, last.completed_on) if last and last.completed_on else plan.start_date
    due_meter = meter_date = None
    if plan.uses_meter and plan.meter_interval:
        base = last.meter_at_completion if last is not None and last.meter_at_completion is not None \
            else meters.baseline(asset, plan.meter, plan.start_date)
        if base is not None:
            due_meter = base + plan.meter_interval
            meter_date = meters.projected_date(asset, plan.meter, due_meter)
            cur = meters.current(asset, plan.meter)
            if meter_date is None and cur is not None and cur >= due_meter - plan.meter_interval * Decimal("0.1"):
                meter_date = on + timedelta(days=HORIZON_DAYS)  # nearly due, usage rate unknown
    options = [(d, r) for d, r in ((cal_due, "calendar"), (meter_date, "meter")) if d is not None]
    if not options:
        return None, due_meter, None
    due, reason = min(options)
    return due, due_meter, reason


def generate(on: date | None = None) -> int:
    """Create work orders due within the horizon, by calendar or meter. Safe to run repeatedly."""
    from . import meters
    on = on or today()
    horizon = on + timedelta(days=HORIZON_DAYS)
    created = 0
    open_wos = {(w.plan_id, w.asset_id): w for w in db.session.execute(
        select(WorkOrder).where(WorkOrder.status == "open")).scalars()}
    last_done: dict[tuple, WorkOrder] = {}
    for w in db.session.execute(select(WorkOrder).where(WorkOrder.status == "done")
                                .order_by(WorkOrder.completed_on, WorkOrder.id)).scalars():
        last_done[(w.plan_id, w.asset_id)] = w
    for plan in db.session.execute(select(MaintenancePlan).where(MaintenancePlan.active.is_(True))).scalars():
        for asset in plan_assets(plan):
            key = (plan.id, asset.id)
            if key in open_wos:
                w = open_wos[key]
                if plan.uses_meter and w.due_meter is not None and w.due_date > on:
                    cur = meters.current(asset, plan.meter)
                    if cur is not None and cur >= w.due_meter:  # meter reached before the calendar date
                        w.due_date, w.due_reason = on, "meter"
                continue
            due, due_meter, reason = schedule(plan, asset, last_done.get(key), on)
            if due is not None and due <= horizon:
                w = WorkOrder(number=next_number(WorkOrder, "WO"), plan_id=plan.id, asset_id=asset.id,
                              plan_type=plan.plan_type, due_date=due, status="open", due_meter=due_meter,
                              due_reason=reason)
                db.session.add(w)
                db.session.flush()
                open_wos[key] = w
                created += 1
    from .calibration import enforce
    enforce(on)  # FRS FR-5.1: hold safety-critical equipment whose calibration is overdue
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
             completed_on: date, notes: str | None, user_id: int | None, readings: dict[str, tuple] | None = None,
             reference_asset_id=None, reference_standard: str | None = None, reference_cert_no: str | None = None,
             reference_cert_expiry: date | None = None, certificate_expires_on: date | None = None,
             meter_value=None, photos: set[str] | None = None, labour_minutes=None) -> WorkOrder | None:
    from . import calibration as cal
    from . import meters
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
    no_photo = [step_label(c) for c in checklist if needs_photo(c) and c not in (photos or set())]
    if no_photo:
        raise RuleError("Attach a photo for: " + ", ".join(no_photo[:3]))
    if wo.plan.uses_meter and meter_value in (None, ""):
        raise RuleError({"meter_value": f"Enter the {meters.METER_KINDS[wo.plan.meter].lower()} reading now."})
    if wo.plan_type in (PlanType.CALIBRATION.value, PlanType.SAFETY.value) and not (certificate_no or "").strip():
        raise RuleError("Enter the certificate / report number for calibration and safety checks.")
    wo_readings, reading_fail, oot = cal.evaluate(wo.plan.measurements or [], readings or {})
    if wo.plan_type in (PlanType.CALIBRATION.value, PlanType.SAFETY.value):
        cal.check_reference(wo, reference_asset_id=reference_asset_id, reference_standard=reference_standard,
                            reference_cert_no=reference_cert_no, reference_cert_expiry=reference_cert_expiry,
                            completed_on=completed_on)
    if wo.plan.uses_meter:
        reading = meters.record(wo.asset, wo.plan.meter, meter_value, user_id=user_id, source="work_order",
                                work_order_id=wo.id, note=f"{wo.number} completed")
        wo.meter_at_completion = reading.value
    if wo.plan.trigger != "meter" and wo.plan.frequency_value:
        next_due = advance(wo.plan, completed_on)
    else:
        next_due = meters.projected_date(wo.asset, wo.plan.meter, wo.meter_at_completion + wo.plan.meter_interval)
    if certificate_expires_on is not None and certificate_expires_on <= completed_on:
        raise RuleError("The certificate expiry must be after the date the work was done.")
    outcome = "fail" if reading_fail or any(v == "fail" for v in results.values()) else "pass"
    wo.results = {c: results[c] for c in checklist}
    wo.readings = wo_readings or None
    wo.out_of_tolerance = oot
    if wo.plan_type in (PlanType.CALIBRATION.value, PlanType.SAFETY.value):
        wo.certificate_expires_on = certificate_expires_on or next_due
    wo.outcome = outcome
    wo.certificate_no = (certificate_no or "").strip() or None
    wo.engineer_name = (engineer_name or "").strip() or None
    wo.completed_on = completed_on
    wo.completed_by_id = user_id
    wo.notes = (notes or "").strip() or None
    wo.labour_minutes = parse_minutes(labour_minutes)
    wo.status = "done"
    from .stock import release_for
    release_for(work_order=wo)
    wo.next_due = next_due
    asset = wo.asset
    event(asset, EventType.WORK_ORDER, note=f"{wo.number} {wo.type_label}: {outcome.upper()}"
          + (f", certificate {wo.certificate_no}" if wo.certificate_no else "") + f"; next due {next_due_label(wo)}")
    if outcome == "fail":
        if wo.plan_type in (PlanType.CALIBRATION.value, PlanType.SAFETY.value) and \
                asset.status not in (AssetStatus.MISSING.value, AssetStatus.CONDEMNED.value):
            set_status(asset, AssetStatus.OUT_OF_SERVICE, EventType.WORK_ORDER,
                       f"Failed {wo.type_label.lower()} ({wo.number})")
        failed = [c for c, v in results.items() if v == "fail"] + \
            [n for n, r in wo_readings.items() if not (r["left_ok"] if r["left"] is not None else r["found_ok"])]
        ticket_svc.create(asset, problem=f"Failed {wo.type_label.lower()} {wo.number}: " + ", ".join(failed),
                          priority=Priority.HIGH.value, user_id=user_id, source="pm_fail", work_order_id=wo.id)
    if oot and wo.plan_type == PlanType.CALIBRATION.value:
        cal.open_investigation(wo)  # FRS FR-5.2
    db.session.flush()
    generate()
    return wo


def overdue_count(asset_filter=None) -> int:
    stmt = select(func.count()).select_from(WorkOrder).where(WorkOrder.status == "open", WorkOrder.due_date < today())
    if asset_filter is not None:
        stmt = stmt.where(WorkOrder.asset_id.in_(asset_filter))
    return db.session.execute(stmt).scalar_one()


def next_due_label(wo: WorkOrder) -> str:
    """When the next service falls due: a date, a meter reading, or both."""
    parts = []
    if wo.next_due:
        parts.append(f"{wo.next_due:%d-%m-%Y}")
    plan = wo.plan
    if plan.uses_meter and wo.meter_at_completion is not None:
        from ..models.service import METER_UNITS
        at = (wo.meter_at_completion + plan.meter_interval).normalize()
        parts.append(f"at {at:f} {METER_UNITS.get(plan.meter, plan.meter)}")
    return " or ".join(parts) or "not yet known"
