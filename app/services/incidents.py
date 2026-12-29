"""FR-15 incidents and manufacturer recalls.

A recall can select every unit by make, model and serial range. Affected units can be put
Out of service in one step. Scanning an affected unit shows a red warning. The recall
cannot close until every unit has a final action, and closure is approved by a second person."""
from __future__ import annotations

from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetStatus, EventType, Incident, IncidentAsset, IncidentKind, Priority)
from ..models.mixins import utcnow
from . import assets as asset_svc
from .common import RuleError, event, next_number, set_status

FINAL_ACTIONS = {"inspected_ok", "repaired", "replaced", "removed"}


def create(*, kind: str, title: str, description: str, severity: str, occurred_on, reference: str | None,
           user_id: int | None, make_id=None, model_id=None, serial_from=None, serial_to=None) -> Incident:
    if kind not in {k.value for k in IncidentKind}:
        raise RuleError("Choose the type.")
    if len((title or "").strip()) < 3 or len((description or "").strip()) < 5:
        raise RuleError("Enter a title and a description.")
    if severity not in {p.value for p in Priority}:
        raise RuleError("Choose the severity.")
    if kind == IncidentKind.RECALL.value and not (reference or "").strip():
        raise RuleError("Enter the manufacturer's recall / FSCA reference.")
    inc = Incident(number=next_number(Incident, "INC"), kind=kind, title=title.strip(), description=description.strip(),
                   severity=severity, occurred_on=occurred_on, reference=(reference or "").strip() or None,
                   reported_by_id=user_id, status="open", make_id=make_id, model_id=model_id,
                   serial_from=(serial_from or "").strip() or None, serial_to=(serial_to or "").strip() or None)
    db.session.add(inc)
    db.session.flush()
    return inc


def select_units(*, make_id=None, model_id=None, serial_from=None, serial_to=None) -> list[Asset]:
    """Every non-disposed asset of the make / model, optionally limited to a serial range
    (compared case-insensitively, as text)."""
    if not make_id and not model_id:
        raise RuleError("Choose at least a make or a model.")
    stmt = select(Asset).where(Asset.status != AssetStatus.DISPOSED.value)
    if model_id:
        stmt = stmt.where(Asset.model_id == model_id)
    if make_id:
        stmt = stmt.where(Asset.make_id == make_id)
    if serial_from:
        stmt = stmt.where(func.upper(Asset.serial_no) >= serial_from.strip().upper())
    if serial_to:
        stmt = stmt.where(func.upper(Asset.serial_no) <= serial_to.strip().upper())
    return list(db.session.execute(stmt.order_by(Asset.tag)).scalars())


def add_units(inc: Incident, assets: list[Asset], *, out_of_service: bool) -> int:
    if inc.status != "open":
        raise RuleError("The incident is closed.")
    existing = {u.asset_id for u in inc.units}
    added = 0
    for a in assets:
        if a.id in existing:
            continue
        unit = IncidentAsset(incident=inc, asset=a)
        db.session.add(unit)
        event(a, EventType.RECALL, note=f"{inc.number} {inc.kind_label}: {inc.title}")
        if out_of_service and a.status in (AssetStatus.IN_STORE.value, AssetStatus.IN_USE.value,
                                           AssetStatus.UNDER_MAINTENANCE.value, AssetStatus.IN_TRANSIT.value):
            set_status(a, AssetStatus.OUT_OF_SERVICE, EventType.RECALL, f"Affected by {inc.number}")
            unit.action, unit.action_at = "out_of_service", utcnow()
        added += 1
    return added


def record_action(unit: IncidentAsset, *, action: str, note: str, user_id: int | None) -> None:
    from ..models import UNIT_ACTIONS
    if unit.incident.status != "open":
        raise RuleError("The incident is closed.")
    if action not in UNIT_ACTIONS:
        raise RuleError("Choose an action.")
    if action in FINAL_ACTIONS and len((note or "").strip()) < 3:
        raise RuleError("Describe what was done.")
    unit.action, unit.action_note, unit.action_by_id, unit.action_at = action, (note or "").strip() or None, user_id, utcnow()
    a = unit.asset
    if action == "out_of_service":
        if a.status in (AssetStatus.IN_STORE.value, AssetStatus.IN_USE.value, AssetStatus.UNDER_MAINTENANCE.value):
            set_status(a, AssetStatus.OUT_OF_SERVICE, EventType.RECALL, f"Affected by {unit.incident.number}")
    elif action in ("inspected_ok", "repaired", "replaced") and a.status == AssetStatus.OUT_OF_SERVICE.value:
        set_status(a, asset_svc.placement_status(a.location, a.department_id), EventType.RECALL,
                   f"{unit.incident.number}: {action.replace('_', ' ')} — {note.strip()}")
    else:
        event(a, EventType.RECALL, note=f"{unit.incident.number}: {action.replace('_', ' ')} — {note.strip()}")


def pending(inc: Incident) -> list[IncidentAsset]:
    return [u for u in inc.units if u.action not in FINAL_ACTIONS]


def close(inc: Incident, *, user, root_cause: str, corrective_action: str) -> None:
    if inc.status != "open":
        raise RuleError("Already closed.")
    if pending(inc):
        raise RuleError(f"{len(pending(inc))} affected unit(s) still have no final action. Every unit needs one before closing.")
    if inc.reported_by_id == user.id:
        raise RuleError("Closure must be approved by someone other than the person who reported it.")
    if len((corrective_action or "").strip()) < 3:
        raise RuleError("Record the corrective action.")
    if inc.kind != IncidentKind.RECALL.value and len((root_cause or "").strip()) < 3:
        raise RuleError("Record the root cause.")
    inc.root_cause = (root_cause or "").strip() or inc.root_cause
    inc.corrective_action = corrective_action.strip()
    inc.status = "closed"
    inc.closure_approved_by_id = user.id
    inc.closed_at = utcnow()


def open_safety_flags(asset: Asset) -> list[Incident]:
    """Open recalls / safety incidents where this unit has no final action: red warning on scan."""
    rows = db.session.execute(
        select(Incident).join(IncidentAsset, IncidentAsset.incident_id == Incident.id)
        .where(IncidentAsset.asset_id == asset.id, Incident.status == "open",
               (IncidentAsset.action.is_(None)) | (IncidentAsset.action.notin_(FINAL_ACTIONS)))).scalars().all()
    return list(rows)
