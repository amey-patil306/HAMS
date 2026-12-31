"""Meter readings: operating hours, cycles / shots, km (EAMS FRS FR-4.1).

Readings never go down, except on a recorded reset (meter replaced or rolled over). The usage rate
over the last 90 days projects when a meter-based PM falls due."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from ..extensions import db
from ..models import METER_KINDS, Asset, MaintenancePlan, MeterReading
from ..models.mixins import utcnow
from ..utils import local_date
from .common import RuleError, today

RATE_WINDOW_DAYS = 90


def parse_value(raw) -> Decimal:
    try:
        v = Decimal(str(raw).strip())
    except (InvalidOperation, AttributeError):
        raise RuleError({"value": "Enter the meter reading as a number."}) from None
    if v < 0 or v >= Decimal("1e12"):
        raise RuleError({"value": "Enter a realistic meter reading."})
    return v.quantize(Decimal("0.01"))


def latest(asset: Asset, meter: str) -> MeterReading | None:
    return db.session.execute(select(MeterReading).where(MeterReading.asset_id == asset.id, MeterReading.meter == meter)
                              .order_by(MeterReading.read_at.desc(), MeterReading.id.desc())).scalars().first()


def current(asset: Asset, meter: str) -> Decimal | None:
    r = latest(asset, meter)
    return r.value if r else None


def record(asset: Asset, meter: str, value, *, user_id: int | None, source: str = "manual", reset: bool = False,
           note: str | None = None, at: datetime | None = None, work_order_id: int | None = None) -> MeterReading:
    if meter not in METER_KINDS:
        raise RuleError({"meter": "Choose the meter."})
    v = parse_value(value)
    at = at or utcnow()
    if at > utcnow() + timedelta(minutes=5):
        raise RuleError("A meter reading cannot be in the future.")
    note = " ".join((note or "").split())[:300] or None
    last = latest(asset, meter)
    if last is not None and v < last.value and not reset:
        raise RuleError({"value": f"Lower than the last reading ({last.value.normalize():f} on "
                                  f"{local_date(last.read_at):%d-%m-%Y}). Tick 'meter reset' if the meter was replaced."})
    if reset and (note is None or len(note) < 3):
        raise RuleError({"note": "Say why the meter was reset."})
    r = MeterReading(asset_id=asset.id, meter=meter, value=v, read_at=at, source=source, reset=reset, note=note,
                     user_id=user_id, work_order_id=work_order_id)
    db.session.add(r)
    db.session.flush()
    return r


def _since_reset(asset: Asset, meter: str, start: datetime | None = None) -> list[MeterReading]:
    stmt = select(MeterReading).where(MeterReading.asset_id == asset.id, MeterReading.meter == meter)
    if start is not None:
        stmt = stmt.where(MeterReading.read_at >= start)
    rows = list(db.session.execute(stmt.order_by(MeterReading.read_at, MeterReading.id)).scalars())
    for i in range(len(rows) - 1, -1, -1):
        if rows[i].reset:
            return rows[i:]
    return rows


def rate_per_day(asset: Asset, meter: str) -> Decimal | None:
    """Average use per day over the last 90 days (since the last reset)."""
    start = utcnow() - timedelta(days=RATE_WINDOW_DAYS)
    rows = _since_reset(asset, meter, start)
    if len(rows) < 2:
        return None
    days = Decimal((rows[-1].read_at - rows[0].read_at).total_seconds()) / Decimal(86400)
    if days < 1:
        return None
    rate = (rows[-1].value - rows[0].value) / days
    return rate if rate > 0 else None


def baseline(asset: Asset, meter: str, start: date) -> Decimal | None:
    """Meter value when a plan started: the last reading on or before the start date, else the first after."""
    rows = _since_reset(asset, meter)
    if not rows:
        return None
    before = [r for r in rows if local_date(r.read_at) <= start]
    return (before[-1] if before else rows[0]).value


def projected_date(asset: Asset, meter: str, due_meter: Decimal) -> date | None:
    cur = current(asset, meter)
    if cur is None:
        return None
    if cur >= due_meter:
        return today()
    rate = rate_per_day(asset, meter)
    if not rate:
        return None
    return today() + timedelta(days=int((due_meter - cur) / rate) + 1)


def meters_for(asset: Asset) -> list[dict]:
    """Meters this asset has readings for, or that one of its active plans uses."""
    kinds = set(db.session.execute(select(MeterReading.meter).where(MeterReading.asset_id == asset.id)).scalars())
    stmt = select(MaintenancePlan.meter).where(MaintenancePlan.active.is_(True), MaintenancePlan.meter.isnot(None),
                                               MaintenancePlan.trigger != "calendar")
    stmt = stmt.where((MaintenancePlan.asset_id == asset.id) |
                      (MaintenancePlan.model_id == asset.model_id if asset.model_id else False))
    kinds |= set(db.session.execute(stmt).scalars())
    out = []
    for k in sorted(kinds):
        if k in METER_KINDS:
            out.append({"meter": k, "label": METER_KINDS[k], "latest": latest(asset, k), "rate": rate_per_day(asset, k)})
    return out


def history(asset: Asset, limit: int = 50) -> list[MeterReading]:
    return list(db.session.execute(select(MeterReading).where(MeterReading.asset_id == asset.id)
                                   .order_by(MeterReading.read_at.desc(), MeterReading.id.desc()).limit(limit)).scalars())


def used_to(asset: Asset, meter: str, until: datetime | None = None) -> Decimal | None:
    """Units used from the first reading up to `until`, across meter resets (EAMS FR-6.4 Units-of-Production).
    None when there is no reading at all. A reset reading counts from zero."""
    stmt = select(MeterReading).where(MeterReading.asset_id == asset.id, MeterReading.meter == meter)
    if until is not None:
        stmt = stmt.where(MeterReading.read_at <= until)
    rows = list(db.session.execute(stmt.order_by(MeterReading.read_at, MeterReading.id)).scalars())
    if not rows:
        return None
    used, prev = Decimal(0), rows[0].value
    for r in rows[1:]:
        used += r.value if r.reset else max(r.value - prev, Decimal(0))
        prev = r.value
    return used
