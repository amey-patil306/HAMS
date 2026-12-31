"""Total cost of ownership and maintenance KPIs (EAMS FRS FR-6.5, Step 10).

TCO per asset = capitalised cost (purchase + freight + installation, as allocated on the GRN)
              + PM / CM labour (minutes recorded x internal labour rate)
              + spares issued (net of returns)
              + external service charges on breakdowns
              + AMC / CMC share (contract value split equally across the assets it covers)
              - salvage (value realised on disposal)

Labour on a breakdown uses the minutes the engineer recorded, else the repair time (work started
to completed, less time spent waiting for parts or a vendor)."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from ..extensions import db
from ..models import Asset, AssetStatus, Contract, Disposal, DisposalStatus, StockMove, Ticket, WorkOrder
from ..utils import IST
from . import settings
from .common import today

ZERO = Decimal("0.00")
COMPONENTS = ("capital", "labour", "spares", "external", "amc", "salvage")
COMPONENT_LABELS = {"capital": "Purchase + installation", "labour": "PM / CM labour", "spares": "Spares",
                    "external": "External service", "amc": "AMC / CMC share", "salvage": "Salvage (less)"}


def labour_rate() -> Decimal:
    try:
        return Decimal(settings.get("labour_rate_per_hour") or "0")
    except ArithmeticError:
        return ZERO


def _q(v) -> Decimal:
    return Decimal(v).quantize(Decimal("0.01"))


def ticket_labour_minutes(t: Ticket) -> int:
    if t.labour_minutes is not None:
        return t.labour_minutes
    rep = t.repair_minutes
    return max(0, (rep or 0) - (t.paused_minutes or 0)) if t.resolved_at else 0


def tco(asset_ids: list[int]) -> dict[int, dict[str, Decimal]]:
    out = {i: dict.fromkeys(COMPONENTS, ZERO) for i in asset_ids}
    if not asset_ids:
        return out
    ids = list(asset_ids)
    rate = labour_rate()
    minutes = defaultdict(int)
    for a_id, cost in db.session.execute(select(Asset.id, Asset.cost).where(Asset.id.in_(ids))):
        out[a_id]["capital"] = _q(cost or 0)
    for t in db.session.execute(select(Ticket).where(Ticket.asset_id.in_(ids))).scalars():
        minutes[t.asset_id] += ticket_labour_minutes(t)
        out[t.asset_id]["external"] += _q(t.cost or 0)
    for a_id, m in db.session.execute(select(WorkOrder.asset_id, func.sum(WorkOrder.labour_minutes))
                                      .where(WorkOrder.asset_id.in_(ids), WorkOrder.status == "done")
                                      .group_by(WorkOrder.asset_id)):
        minutes[a_id] += int(m or 0)
    for a_id, m in minutes.items():
        out[a_id]["labour"] = _q(Decimal(m) / 60 * rate)
    for a_id, v in db.session.execute(select(StockMove.asset_id, func.sum(StockMove.value))
                                      .where(StockMove.asset_id.in_(ids), StockMove.kind.in_(["issue", "return"]))
                                      .group_by(StockMove.asset_id)):
        out[a_id]["spares"] = _q(-(v or 0))
    wanted = set(ids)
    for c in db.session.execute(select(Contract).where(Contract.value.isnot(None))).scalars():
        covered = list(c.assets)
        if covered:
            share = Decimal(c.value) / len(covered)
            for a in covered:
                if a.id in wanted:
                    out[a.id]["amc"] += _q(share)
    for a_id, v in db.session.execute(select(Disposal.asset_id, Disposal.value_realised).where(
            Disposal.asset_id.in_(ids), Disposal.status == DisposalStatus.DISPOSED.value)):
        out[a_id]["salvage"] = _q(v or 0)
    for row in out.values():
        row["total"] = sum((row[k] for k in COMPONENTS if k != "salvage"), ZERO) - row["salvage"]
    return out


# ----------------------------------------------------------------------------- KPIs

def _window(date_from: date | None, date_to: date | None) -> tuple[date, date]:
    end = date_to or today()
    start = date_from or (end - timedelta(days=364))
    return start, end


def kpis(asset_filter, date_from: date | None = None, date_to: date | None = None) -> dict:
    """Fleet KPIs for the visible assets over the window (default: last 12 months)."""
    start, end = _window(date_from, date_to)
    t0 = datetime.combine(start, time.min, tzinfo=IST)
    t1 = datetime.combine(end + timedelta(days=1), time.min, tzinfo=IST)
    hours = Decimal((t1 - t0).total_seconds()) / 3600
    in_service = db.session.execute(select(func.count()).select_from(Asset).where(
        Asset.id.in_(asset_filter), Asset.status.notin_([AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value,
                                                          AssetStatus.PENDING_COMMISSIONING.value]))).scalar_one()
    failures = list(db.session.execute(select(Ticket).where(Ticket.asset_id.in_(asset_filter), Ticket.opened_at >= t0,
                                                            Ticket.opened_at < t1)).scalars())
    downtime = sum(min(t.downtime_minutes or 0, int(hours * 60)) for t in failures)
    repaired = [t for t in db.session.execute(select(Ticket).where(
        Ticket.asset_id.in_(asset_filter), Ticket.resolved_at >= t0, Ticket.resolved_at < t1)).scalars()
        if t.repair_minutes is not None]
    op_hours = max(Decimal(0), in_service * hours - Decimal(downtime) / 60)
    wos = list(db.session.execute(select(WorkOrder).where(WorkOrder.asset_id.in_(asset_filter),
                                                          WorkOrder.status != "cancelled", WorkOrder.due_date >= start,
                                                          WorkOrder.due_date <= min(end, today()))).scalars())
    on_time = sum(1 for w in wos if w.status == "done" and w.done_on_time)
    due = sum(1 for w in wos if w.status == "done" or w.due_date < today())
    from . import calibration
    from .stock import balances
    bal = balances()
    tracked = [b for b in bal if b.level is not None and (b.level.min_qty or b.level.reorder_qty)]
    return {
        "start": start, "end": end, "assets": in_service, "failures": len(failures),
        "mtbf_hours": (op_hours / len(failures)) if failures else None,
        "mttr_minutes": (sum(t.repair_minutes for t in repaired) // len(repaired)) if repaired else None,
        "pm_due": due, "pm_on_time": on_time, "pm_compliance": (Decimal(on_time) * 100 / due) if due else None,
        "calibration_overdue": calibration.overdue_percent(calibration.register(asset_filter=asset_filter)),
        "stock_tracked": len(tracked), "stock_out": sum(1 for b in tracked if b.state == "out"),
        "stockout_rate": (Decimal(sum(1 for b in tracked if b.state == "out")) * 100 / len(tracked)) if tracked else None,
    }
