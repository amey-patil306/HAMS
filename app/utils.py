"""Display helpers: dates as DD-MM-YYYY in India time, money in rupees."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_local() -> datetime:
    return datetime.now(IST)


def today_local() -> date:
    return now_local().date()


def local_date(v: datetime) -> date:
    """The India date of a stored (UTC) timestamp."""
    return to_local(v).date()


def fmt_date(v) -> str:
    if v is None or v == "":
        return ""
    if isinstance(v, datetime):
        v = to_local(v).date()
    if isinstance(v, date):
        return v.strftime("%d-%m-%Y")
    return str(v)


def to_local(v: datetime) -> datetime:
    if v.tzinfo is None:
        v = v.replace(tzinfo=timezone.utc)
    return v.astimezone(IST)


def fmt_datetime(v) -> str:
    if not v:
        return ""
    return to_local(v).strftime("%d-%m-%Y %H:%M")


def fmt_money(v) -> str:
    """Indian grouping: 12,34,567.00"""
    if v is None or v == "":
        return ""
    d = Decimal(v).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    neg = d < 0
    whole, frac = f"{abs(d):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        whole = ",".join(groups + [tail])
    return f"{'-' if neg else ''}₹{whole}.{frac}"


def fmt_num(v) -> str:
    """A quantity or reading without trailing zeros or scientific notation: 23890, 2.8, 0.25."""
    if v is None or v == "":
        return ""
    from decimal import Decimal
    d = Decimal(str(v))
    if d == d.to_integral_value():
        return f"{d.quantize(Decimal(1)):f}"
    return f"{d.normalize():f}"
