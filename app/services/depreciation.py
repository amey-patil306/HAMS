"""FR-20 depreciation by Indian financial year (April to March).

Method (SLM, WDV or UOP), useful life and residual % are set per category by Finance; an asset's
own useful life overrides the category's. Money is Decimal throughout. A closed year is a
frozen snapshot: later changes to settings or assets do not alter it.

UOP (Units-of-Production, EAMS FRS FR-6.4) spreads cost less residual over the units the category
expects in an asset's life (operating hours, cycles or km), using the asset's meter ledger, which
technicians and telemetry gateways feed. An asset with no meter reading yet falls back to SLM."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select

from ..extensions import db
from ..models import Asset, AssetStatus, Disposal, DisposalStatus, FinancialYearClose
from .common import RuleError, today

CENT = Decimal("0.01")


def q(v) -> Decimal:
    return Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def fy_bounds(start_year: int) -> tuple[date, date]:
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


def fy_of(d: date) -> int:
    return d.year if d.month >= 4 else d.year - 1


def fy_label(start_year: int) -> str:
    return f"FY {start_year}-{str(start_year + 1)[-2:]}"


def capitalised_on(a: Asset) -> date | None:
    """Depreciation start. Assets still in CWIP (pending commissioning) are not capitalised;
    commissioned assets use their commissioning date (FRS FR-2.2); older records fall back
    to purchase / invoice / installation date."""
    if a.status == AssetStatus.PENDING_COMMISSIONING.value:
        return None
    return a.capitalised_on or a.purchase_date or a.invoice_date or a.installation_date


def params(a: Asset) -> tuple[str, int, Decimal]:
    cat = a.category
    method = (cat.depreciation_method if cat else "SLM") or "SLM"
    life = a.useful_life_years or (cat.useful_life_years if cat else None) or 10
    residual = Decimal(cat.residual_percent if cat else 5) / 100
    return method, life, residual


def value_at(a: Asset, d: date) -> Decimal | None:
    """Book value at the end of day d (None if not yet capitalised or no cost)."""
    start = capitalised_on(a)
    if a.cost is None or start is None or d < start:
        return None
    method, life, residual = params(a)
    cost = Decimal(a.cost)
    floor = cost * residual
    years = Decimal((d - start).days + 1) / Decimal("365.25")
    if method == "UOP" and (fraction := _uop_fraction(a, d)) is not None:
        return q(max(cost - (cost - floor) * fraction, floor))
    if method == "WDV" and cost > 0 and residual > 0:
        rate = 1 - float(residual) ** (1 / life)
        v = cost * Decimal(str((1 - rate) ** float(years)))
    else:
        v = cost - (cost - floor) * min(years / life, Decimal(1))
    return q(max(v, floor))


METHODS = {"SLM": "Straight line", "WDV": "Written-down value", "UOP": "Units of production"}


def _uop_fraction(a: Asset, d: date) -> Decimal | None:
    """Share of lifetime units used by the end of day d (IST), or None if UOP cannot apply."""
    from ..utils import IST
    from .meters import used_to
    cat = a.category
    if cat is None or not cat.uop_meter or not cat.uop_total_units or Decimal(cat.uop_total_units) <= 0:
        return None
    until = datetime.combine(d, time.max, tzinfo=IST).astimezone(timezone.utc)
    used = used_to(a, cat.uop_meter, until)
    if used is None:
        return None
    return min(used / Decimal(cat.uop_total_units), Decimal(1))


def current_book_value(a: Asset) -> Decimal | None:
    return value_at(a, today())


@dataclass
class FYRow:
    asset_id: int
    tag: str
    name: str
    category: str
    department_id: int | None
    department: str
    method: str
    life: int
    cost: Decimal
    capitalised: str
    opening: Decimal
    additions: Decimal
    depreciation: Decimal
    disposals: Decimal
    closing: Decimal
    sale_value: Decimal
    gain_loss: Decimal


def compute_fy(start_year: int) -> list[FYRow]:
    fy_start, fy_end = fy_bounds(start_year)
    disposals = {d.asset_id: d for d in db.session.execute(
        select(Disposal).where(Disposal.status == DisposalStatus.DISPOSED.value)).scalars()}
    rows = []
    for a in db.session.execute(select(Asset).where(Asset.cost.isnot(None)).order_by(Asset.tag)).scalars():
        cap = capitalised_on(a)
        if cap is None or cap > fy_end:
            continue
        disp = disposals.get(a.id)
        if disp and disp.disposal_date and disp.disposal_date < fy_start:
            continue
        method, life, _ = params(a)
        opening = value_at(a, fy_start - timedelta(days=1)) if cap < fy_start else Decimal(0)
        opening = opening or Decimal(0)
        additions = q(a.cost) if cap >= fy_start else Decimal(0)
        disposed_in_year = disp is not None and disp.disposal_date and fy_start <= disp.disposal_date <= fy_end
        end = disp.disposal_date if disposed_in_year else fy_end
        value_end = value_at(a, end) or Decimal(0)
        dep = q(opening + additions - value_end)
        disposals_v = value_end if disposed_in_year else Decimal(0)
        closing = Decimal(0) if disposed_in_year else value_end
        sale = q(disp.value_realised or 0) if disposed_in_year else Decimal(0)
        rows.append(FYRow(a.id, a.tag, a.name, a.category.name if a.category else "", a.department_id,
                          a.department.name if a.department else "", method, life, q(a.cost),
                          cap.strftime("%d-%m-%Y"), q(opening), additions, dep, q(disposals_v), q(closing), sale,
                          q(sale - disposals_v) if disposed_in_year else Decimal(0)))
    return rows


MONEY_FIELDS = ("cost", "opening", "additions", "depreciation", "disposals", "closing", "sale_value", "gain_loss")


def fy_rows(start_year: int) -> tuple[list[dict], bool]:
    """(rows as dicts, is_closed). Closed years come from the frozen snapshot."""
    closed = db.session.execute(select(FinancialYearClose).where(
        FinancialYearClose.fy_start_year == start_year)).scalar_one_or_none()
    if closed is not None:
        return [{**r, **{k: Decimal(r[k]) for k in MONEY_FIELDS}} for r in closed.snapshot["rows"]], True
    return [r.__dict__.copy() for r in compute_fy(start_year)], False


def close_year(start_year: int, *, user_id: int) -> FinancialYearClose:
    _, fy_end = fy_bounds(start_year)
    if fy_end >= today():
        raise RuleError("A financial year can be closed only after 31 March.")
    if db.session.execute(select(FinancialYearClose).where(FinancialYearClose.fy_start_year == start_year)).first():
        raise RuleError("That year is already closed.")
    rows = [{**r.__dict__, **{k: str(getattr(r, k)) for k in MONEY_FIELDS}} for r in compute_fy(start_year)]
    c = FinancialYearClose(fy_start_year=start_year, closed_by_id=user_id, snapshot={"rows": rows})
    db.session.add(c)
    return c


def totals(rows: list[dict]) -> dict:
    return {k: q(sum((r[k] for r in rows), Decimal(0))) for k in MONEY_FIELDS}
