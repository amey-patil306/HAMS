"""Calibration / repair swaps (EAMS FRS FR-3.2).

A stand-in unit of the same kind (sub-category or model) takes the primary's place (department and location) while
the primary is away for calibration or repair. Both assignments are recorded; restoring puts each
unit back where it was. A primary cannot be restored while it is still unserviceable or its
calibration is overdue."""
from __future__ import annotations

from datetime import date

from sqlalchemy import or_, select

from ..extensions import db
from ..models import SWAP_REASONS, Asset, AssetStatus, Swap
from ..models.mixins import utcnow
from . import assets as asset_svc
from .common import RuleError, next_number, set_status, today

S = AssetStatus
STANDIN_OK = (S.IN_STORE.value, S.IN_USE.value, S.IDLE.value)
NOT_BACK = (S.UNDER_MAINTENANCE.value, S.OUT_OF_SERVICE.value, S.ON_HOLD.value, S.MISSING.value,
            S.PENDING_COMMISSIONING.value)


def same_kind(primary: Asset, other: Asset) -> bool:
    """A stand-in must do the same job: same sub-category if the primary has one, else the same model
    if it has one, else the same category."""
    if primary.category_id != other.category_id:
        return False
    if primary.sub_category_id:
        return other.sub_category_id == primary.sub_category_id
    if primary.model_id:
        return other.model_id == primary.model_id
    return True


def active_for(asset: Asset) -> Swap | None:
    return db.session.execute(select(Swap).where(Swap.status == "active", or_(
        Swap.primary_id == asset.id, Swap.standin_id == asset.id))).scalars().first()


def _place(asset: Asset, department_id, location_id, note: str) -> None:
    if (asset.department_id, asset.location_id) != (department_id, location_id):
        asset_svc.move(asset, department_id=department_id, location_id=location_id, note=note)
    if asset.status == S.IDLE.value:
        loc = asset.location
        set_status(asset, asset_svc.placement_status(loc, asset.department_id), asset_svc.EventType.STATUS, note)


def start(primary: Asset, standin: Asset, *, reason: str, due_back: date, user_id: int | None, note: str = "",
          send_to_location_id: int | None = None, ticket_id: int | None = None,
          work_order_id: int | None = None) -> Swap:
    from .calibration import blocked_reason
    if reason not in SWAP_REASONS:
        raise RuleError({"reason": "Choose why the primary is going away."})
    if due_back is None or due_back <= today():
        raise RuleError({"due_back": "The due-back date must be after today."})
    if primary.id == standin.id:
        raise RuleError("Choose a different unit as the stand-in.")
    if not same_kind(primary, standin):
        raise RuleError("The stand-in must be the same kind of equipment (same sub-category, or the same model).")
    if primary.status in (S.DISPOSED.value, S.CONDEMNED.value, S.MISSING.value):
        raise RuleError(f"A {primary.status_label.lower()} asset cannot be swapped.")
    if standin.status not in STANDIN_OK:
        raise RuleError(f"The stand-in is {standin.status_label.lower()} and cannot be used.")
    if why := blocked_reason(standin):
        raise RuleError("The stand-in cannot be used. " + why)
    for a in (primary, standin):
        if (sw := active_for(a)) is not None:
            raise RuleError(f"{a.tag} is already part of swap {sw.number}.")
    sw = Swap(number=next_number(Swap, "SWP"), primary_id=primary.id, standin_id=standin.id, reason=reason,
              due_back=due_back, note=" ".join((note or "").split()) or None, status="active",
              primary_department_id=primary.department_id, primary_location_id=primary.location_id,
              standin_department_id=standin.department_id, standin_location_id=standin.location_id,
              ticket_id=ticket_id, work_order_id=work_order_id, started_by_id=user_id)
    db.session.add(sw)
    db.session.flush()
    label = SWAP_REASONS[reason].lower()
    if send_to_location_id:
        from ..models import Location
        loc = db.session.get(Location, int(send_to_location_id))
        if loc is None or not loc.active:
            raise RuleError({"send_to_location_id": "choose an active location"})
        dest = (loc.department_id, loc.id)
    else:
        dest = (standin.department_id, standin.location_id)
    _place(standin, primary.department_id, primary.location_id, f"{sw.number}: standing in for {primary.tag} ({label})")
    if (primary.department_id, primary.location_id) != dest:
        asset_svc.move(primary, department_id=dest[0], location_id=dest[1],
                       note=f"{sw.number}: away for {label}; {standin.tag} standing in")
    return sw


def restore(sw: Swap, *, user_id: int | None, note: str = "") -> None:
    from .calibration import blocked_reason
    if sw.status != "active":
        raise RuleError("This swap is already closed.")
    p, s = sw.primary, sw.standin
    if p.status in NOT_BACK:
        raise RuleError(f"{p.tag} is still {p.status_label.lower()}; it cannot go back yet.")
    if why := blocked_reason(p):
        raise RuleError(why)
    extra = f": {' '.join(note.split())}" if note and note.strip() else ""
    if (p.department_id, p.location_id) != (sw.primary_department_id, sw.primary_location_id):
        asset_svc.move(p, department_id=sw.primary_department_id, location_id=sw.primary_location_id,
                       note=f"{sw.number}: back from {sw.reason_label.lower()}{extra}")
    if s.status not in (S.DISPOSED.value, S.MISSING.value) and \
            (s.department_id, s.location_id) != (sw.standin_department_id, sw.standin_location_id):
        asset_svc.move(s, department_id=sw.standin_department_id, location_id=sw.standin_location_id,
                       note=f"{sw.number}: stand-in returned{extra}")
    sw.status, sw.restored_at, sw.restored_by_id = "restored", utcnow(), user_id


def overdue() -> list[Swap]:
    return list(db.session.execute(select(Swap).where(Swap.status == "active", Swap.due_back < today())
                                   .order_by(Swap.due_back)).scalars())


def standin_candidates(primary: Asset) -> list[Asset]:
    from .calibration import blocked_reason
    busy = {i for row in db.session.execute(select(Swap.primary_id, Swap.standin_id).where(Swap.status == "active"))
            for i in row}
    stmt = select(Asset).where(Asset.category_id == primary.category_id, Asset.id != primary.id,
                               Asset.status.in_(STANDIN_OK)).order_by(Asset.status, Asset.tag).limit(200)
    return [a for a in db.session.execute(stmt).scalars()
            if a.id not in busy and same_kind(primary, a) and not blocked_reason(a)]
