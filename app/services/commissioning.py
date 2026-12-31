"""FRS FR-2.3 commissioning gate and FR-2.2 capitalisation.

An asset received on a GRN stays Pending commissioning (CWIP) until an engineer records a
passing commissioning: every check passed (or not applicable), the safety inspection itself
passed, baseline readings written down, and the warranty document on file (or a reason why
there is none). A pass sets the capitalisation date, which is when depreciation starts, and
releases the asset to In store / In use. A fail is recorded and the asset stays in CWIP.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy import select

from ..extensions import db
from ..models import Asset, AssetStatus, Attachment, Commissioning, EventType, Location
from ..models.mixins import utcnow
from . import assets as asset_svc
from .common import RuleError, add_months, event, today

CHECKS: dict[str, str] = {
    "safety": "Physical / mechanical safety inspection",
    "electrical": "Electrical safety or pressure test",
    "functional": "Functional test against the manufacturer's specification",
    "accessories": "Accessories, manuals and consumables received as ordered",
    "training": "User training given to the department",
}
MUST_PASS = {"safety"}  # cannot be marked not applicable
RESULTS = {"pass": "Pass", "fail": "Fail", "na": "Not applicable"}


def has_warranty_document(asset: Asset) -> bool:
    return db.session.execute(select(Attachment.id).where(
        Attachment.entity_type == "asset", Attachment.entity_id == asset.id, Attachment.kind == "warranty",
        Attachment.superseded_by_id.is_(None)).limit(1)).first() is not None


def history(asset: Asset) -> list[Commissioning]:
    return list(db.session.execute(select(Commissioning).where(Commissioning.asset_id == asset.id)
                                   .order_by(Commissioning.id.desc())).scalars())


def commission(asset: Asset, *, results: dict[str, str], baseline_readings: str, commissioned_on: date | None,
               no_warranty_reason: str | None, remarks: str | None, location_id: int | None,
               department_id: int | None, user_id: int) -> Commissioning:
    if asset.status != AssetStatus.PENDING_COMMISSIONING.value:
        raise RuleError("Only an asset that is pending commissioning can be commissioned.")
    errors: dict[str, str] = {}
    clean: dict[str, str] = {}
    for key, label in CHECKS.items():
        r = results.get(key)
        if r not in RESULTS:
            errors[f"check.{key}"] = f"{label}: choose a result"
        elif r == "na" and key in MUST_PASS:
            errors[f"check.{key}"] = f"{label} cannot be skipped"
        else:
            clean[key] = r
    baseline = (baseline_readings or "").strip()
    if len(baseline) < 3:
        errors["baseline_readings"] = "Record the baseline readings taken at installation."
    on = commissioned_on or today()
    if on > today():
        errors["commissioned_on"] = "cannot be in the future"
    received = asset.purchase_date
    if received and on < received:
        errors["commissioned_on"] = f"is before the goods were received ({received:%d-%m-%Y})"
    for k, v in (("baseline_readings", baseline), ("remarks", remarks), ("no_warranty_reason", no_warranty_reason)):
        if asset_svc.contains_secret(v):
            errors[k] = "Passwords and recovery keys must not be recorded."
    if errors:
        raise RuleError(errors)

    passed = all(v != "fail" for v in clean.values())
    nwr = (no_warranty_reason or "").strip() or None
    if passed and not has_warranty_document(asset) and not nwr:
        raise RuleError({"no_warranty_reason": "Upload the warranty card on the asset first, or say why there is no "
                                               "manufacturer warranty."})

    rec = Commissioning(asset_id=asset.id, commissioned_on=on, results=clean, baseline_readings=baseline,
                        no_warranty_reason=nwr, remarks=(remarks or "").strip() or None,
                        outcome="pass" if passed else "fail", performed_by_id=user_id, performed_at=utcnow())
    db.session.add(rec)
    if not passed:
        failed = ", ".join(CHECKS[k].lower() for k, v in clean.items() if v == "fail")
        event(asset, EventType.COMMISSIONED, note=f"Commissioning FAILED ({failed}); stays in CWIP",
              from_status=asset.status, to_status=asset.status)
        return rec

    # Place it where it was installed, if that differs from where it was received.
    if (location_id or department_id) and (location_id != asset.location_id or department_id != asset.department_id):
        loc = db.session.get(Location, location_id) if location_id else None
        dept = department_id or (loc.department_id if loc else None)
        asset_svc.move(asset, department_id=dept, location_id=location_id, note="Installed at commissioning")

    asset.capitalised_on = on
    if asset.installation_date is None:
        asset.installation_date = on
    line = asset.grn_line
    if line is not None and line.warranty_months and asset.warranty_end is None:
        asset.warranty_start = on
        asset.warranty_end = date.fromordinal(add_months(on, line.warranty_months).toordinal() - 1)
    old = asset.status
    # Look the location up by id: the relationship may still hold the pre-move object.
    loc_now = db.session.get(Location, asset.location_id) if asset.location_id else None
    new = asset_svc.placement_status(loc_now, asset.department_id)
    asset.status = new.value
    asset.status_changed_at = utcnow()
    event(asset, EventType.COMMISSIONED, from_status=old, to_status=new.value,
          note=f"Commissioned and capitalised on {on:%d-%m-%Y}")
    return rec
