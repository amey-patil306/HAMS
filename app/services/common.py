"""Small helpers shared by the Phase 2/3 services."""
from __future__ import annotations

import calendar
from datetime import date

from sqlalchemy import func, select

from ..extensions import db
from ..models import Asset, AssetEvent, AssetStatus, EventType
from ..models.mixins import utcnow
from ..utils import today_local
from . import audit
from .assets import AssetError


# One exception type for "a business rule refused this"; the message is shown to the user.
RuleError = AssetError


def next_number(model, prefix: str) -> str:
    """Readable running numbers per year: TKT-2026-00042. Unique index backs it up."""
    year = today_local().year
    stem = f"{prefix}-{year}-"
    last = db.session.execute(select(func.max(model.number)).where(model.number.like(stem + "%"))).scalar()
    n = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{stem}{n:05d}"


def parse_minutes(raw, label: str = "Labour time") -> int | None:
    """Optional whole minutes, 0-10000."""
    if raw in (None, ""):
        return None
    try:
        m = int(str(raw).strip())
    except ValueError:
        raise RuleError(f"{label}: enter whole minutes.") from None
    if not 0 <= m <= 10000:
        raise RuleError(f"{label}: enter between 0 and 10000 minutes.")
    return m


def add_months(d: date, months: int) -> date:
    m = d.month - 1 + months
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def event(asset: Asset, etype: EventType, *, note: str | None = None, from_status: str | None = None,
          to_status: str | None = None, **kw) -> AssetEvent:
    uid, _, ip = audit.actor()
    ev = AssetEvent(asset=asset, event_type=etype.value, user_id=uid, ip=ip, at=utcnow(), note=note,
                    from_status=from_status, to_status=to_status,
                    from_department_id=kw.get("from_department_id", asset.department_id),
                    to_department_id=kw.get("to_department_id", asset.department_id),
                    from_location_id=kw.get("from_location_id", asset.location_id),
                    to_location_id=kw.get("to_location_id", asset.location_id), person=kw.get("person"))
    db.session.add(ev)
    return ev


def set_status(asset: Asset, new: AssetStatus, etype: EventType, note: str) -> None:
    old = asset.status
    if old == new.value:
        return
    asset.status = new.value
    asset.status_changed_at = utcnow()
    event(asset, etype, note=note, from_status=old, to_status=new.value)


def ensure_serviceable(asset: Asset) -> None:
    if asset.status in (AssetStatus.DISPOSED.value,):
        raise RuleError("Disposed assets cannot be serviced.")


def today() -> date:
    return today_local()
