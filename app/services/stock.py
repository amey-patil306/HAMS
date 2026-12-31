"""EAMS FRS slice 2: spare parts (FR-6.1 balances, FR-6.2 reservations and issues,
FR-6.3 chargeback with markup and MRP cap).

Rules
* Issues take stock first-expiry-first-out (FEFO), then oldest receipt. Expired lots are
  never issued.
* Available = on hand (not expired) - open reservations. A reservation for the same ticket
  or work order does not block its own issue; the issue fulfils it.
* Every quantity change writes a StockMove (ledger). Lots carry the balance; the ledger
  carries the history, value and chargeback.
* Chargeback: an issue against an asset bills the asset's department. Price per unit =
  cost x (1 + stock-point markup %), capped at the part's MRP when one is set.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import func, or_, select

from ..extensions import db
from ..models import (Part, Reservation, StockLevel, StockLot, StockMove, StockPoint, Ticket, WorkOrder)
from ..models.mixins import utcnow
from . import assets as asset_svc
from . import audit
from .common import RuleError, today

ZERO = Decimal(0)
Q3 = Decimal("0.001")
CENT = Decimal("0.01")
RATE = Decimal("0.0001")
EXPIRY_WARN_DAYS = 60


def qty(raw, *, field="qty", allow_zero=False) -> Decimal:
    try:
        v = Decimal(str(raw).replace(",", "").strip()).quantize(Q3, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise RuleError({field: f"'{raw}' is not a quantity"}) from None
    if v < 0 or (v == 0 and not allow_zero):
        raise RuleError({field: "must be more than zero" if not allow_zero else "cannot be negative"})
    return v


def money(v) -> Decimal:
    return Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def rate(v) -> Decimal:
    return Decimal(v).quantize(RATE, rounding=ROUND_HALF_UP)


def fmt_qty(v) -> str:
    from ..utils import fmt_num
    return fmt_num(v or 0)


def _part(part_id) -> Part:
    p = db.session.get(Part, int(part_id)) if str(part_id or "").isdigit() else None
    if p is None or not p.active:
        raise RuleError({"part_id": "choose an active part"})
    return p


def _point(sp_id, field="stock_point_id") -> StockPoint:
    sp = db.session.get(StockPoint, int(sp_id)) if str(sp_id or "").isdigit() else None
    if sp is None or not sp.active:
        raise RuleError({field: "choose an active stock point"})
    return sp


def _note(note: str | None) -> str | None:
    n = (note or "").strip() or None
    if asset_svc.contains_secret(n):
        raise RuleError("Passwords and recovery keys must not be recorded.")
    return n


def _move(kind: str, part: Part, sp: StockPoint, lot: StockLot | None, q: Decimal, unit_cost: Decimal, **kw) -> StockMove:
    uid, _, _ = audit.actor()
    m = StockMove(kind=kind, part=part, stock_point=sp, lot=lot, qty=q, unit_cost=rate(unit_cost),
                  value=money(q * unit_cost), user_id=uid, at=utcnow(), **kw)
    db.session.add(m)
    return m


# ----------------------------------------------------------------------------- balances

def lots(part_id: int, sp_id: int, *, usable_only=False) -> list[StockLot]:
    stmt = select(StockLot).where(StockLot.part_id == part_id, StockLot.stock_point_id == sp_id, StockLot.qty > 0)
    if usable_only:
        stmt = stmt.where(or_(StockLot.expiry_date.is_(None), StockLot.expiry_date >= today()))
    # FEFO: earliest expiry first (no expiry last), then oldest receipt
    stmt = stmt.order_by(StockLot.expiry_date.is_(None), StockLot.expiry_date, StockLot.received_on, StockLot.id)
    return list(db.session.execute(stmt).scalars())


def on_hand(part_id: int, sp_id: int, *, usable_only=False) -> Decimal:
    return sum((Decimal(lot.qty) for lot in lots(part_id, sp_id, usable_only=usable_only)), ZERO)


def reserved(part_id: int, sp_id: int, *, exclude: dict | None = None) -> Decimal:
    stmt = select(Reservation).where(Reservation.part_id == part_id, Reservation.stock_point_id == sp_id,
                                     Reservation.status == "open")
    total = ZERO
    for r in db.session.execute(stmt).scalars():
        if exclude and ((exclude.get("ticket_id") and r.ticket_id == exclude["ticket_id"]) or
                        (exclude.get("work_order_id") and r.work_order_id == exclude["work_order_id"])):
            continue
        total += r.open_qty
    return total


def available(part_id: int, sp_id: int, *, exclude: dict | None = None) -> Decimal:
    return on_hand(part_id, sp_id, usable_only=True) - reserved(part_id, sp_id, exclude=exclude)


def level(part_id: int, sp_id: int) -> StockLevel | None:
    return db.session.execute(select(StockLevel).where(StockLevel.part_id == part_id,
                                                       StockLevel.stock_point_id == sp_id)).scalar_one_or_none()


@dataclass
class Balance:
    part: Part
    stock_point: StockPoint
    on_hand: Decimal
    usable: Decimal
    reserved: Decimal
    value: Decimal
    level: StockLevel | None
    next_expiry: date | None
    expired_qty: Decimal

    @property
    def available(self) -> Decimal:
        return self.usable - self.reserved

    @property
    def state(self) -> str:
        """out / low / expiring / ok — worst first."""
        if self.usable <= 0:
            return "out"
        if self.level is not None and self.available <= Decimal(self.level.reorder_qty or 0) and self.level.reorder_qty:
            return "low"
        if self.expired_qty > 0 or (self.next_expiry and self.next_expiry <= today() + timedelta(days=EXPIRY_WARN_DAYS)):
            return "expiring"
        return "ok"

    @property
    def suggested_order(self) -> Decimal:
        if self.level is None or not self.level.max_qty or self.state not in ("out", "low"):
            return ZERO
        return max(Decimal(self.level.max_qty) - self.available, ZERO)


def balances(*, part_id: int | None = None, stock_point_id: int | None = None, q: str | None = None) -> list[Balance]:
    """One row per part x stock point that has stock, a reservation, or a reorder rule."""
    t = today()
    keys: set[tuple[int, int]] = set()
    lot_stmt = select(StockLot.part_id, StockLot.stock_point_id).where(StockLot.qty > 0)
    lvl_stmt = select(StockLevel.part_id, StockLevel.stock_point_id)
    res_stmt = select(Reservation.part_id, Reservation.stock_point_id).where(Reservation.status == "open")
    for stmt in (lot_stmt, lvl_stmt, res_stmt):
        keys |= {(p, s) for p, s in db.session.execute(stmt)}
    parts = {p.id: p for p in db.session.execute(select(Part)).scalars()}
    points = {s.id: s for s in db.session.execute(select(StockPoint)).scalars()}
    out = []
    for pid, sid in keys:
        if (part_id and pid != part_id) or (stock_point_id and sid != stock_point_id):
            continue
        p = parts[pid]
        if q and q.lower() not in (p.code + " " + p.name + " " + (p.group or "")).lower():
            continue
        ls = lots(pid, sid)
        usable = [x for x in ls if x.expiry_date is None or x.expiry_date >= t]
        out.append(Balance(p, points[sid], sum((Decimal(x.qty) for x in ls), ZERO),
                           sum((Decimal(x.qty) for x in usable), ZERO), reserved(pid, sid),
                           money(sum((Decimal(x.qty) * Decimal(x.unit_cost) for x in ls), ZERO)), level(pid, sid),
                           min((x.expiry_date for x in usable if x.expiry_date), default=None),
                           sum((Decimal(x.qty) for x in ls if x.expiry_date and x.expiry_date < t), ZERO)))
    order = {"out": 0, "low": 1, "expiring": 2, "ok": 3}
    out.sort(key=lambda b: (order[b.state], b.part.code.lower(), b.stock_point.name.lower()))
    return out


# ----------------------------------------------------------------------------- receipts

def receive(part: Part, sp: StockPoint, q: Decimal, *, unit_cost=None, batch_no: str | None = None,
            expiry_date: date | None = None, grn_line_id: int | None = None, note: str | None = None,
            kind: str = "receipt") -> StockMove:
    batch_no = " ".join((batch_no or "").split()) or None
    if part.tracks_batch and not batch_no:
        raise RuleError({"batch_no": f"{part.code} needs a batch number"})
    if part.tracks_expiry and not expiry_date:
        raise RuleError({"expiry_date": f"{part.code} needs an expiry date"})
    if expiry_date and expiry_date < today() and kind == "receipt":
        raise RuleError({"expiry_date": "this batch has already expired"})
    cost = rate(unit_cost if unit_cost not in (None, "") else (part.standard_cost or 0))
    lot = db.session.execute(select(StockLot).where(
        StockLot.part_id == part.id, StockLot.stock_point_id == sp.id,
        StockLot.batch_no.is_(None) if batch_no is None else StockLot.batch_no == batch_no,
        StockLot.expiry_date.is_(None) if expiry_date is None else StockLot.expiry_date == expiry_date,
        StockLot.unit_cost == cost)).scalars().first()
    if lot is None:
        lot = StockLot(part_id=part.id, stock_point_id=sp.id, batch_no=batch_no, expiry_date=expiry_date, qty=ZERO,
                       unit_cost=cost, received_on=today())
        db.session.add(lot)
    lot.qty = Decimal(lot.qty) + q
    return _move(kind, part, sp, lot, q, cost, grn_line_id=grn_line_id, note=_note(note))


# ----------------------------------------------------------------------------- issues

def _target(ticket: Ticket | None, work_order: WorkOrder | None):
    if bool(ticket) == bool(work_order):
        raise RuleError("Issue against exactly one ticket or work order.")
    obj = ticket or work_order
    if ticket is not None and ticket.status in ("resolved", "qa_verified", "closed"):
        raise RuleError(f"{ticket.number} is {ticket.status}; spares can no longer be issued to it.")
    if work_order is not None and work_order.status != "open":
        raise RuleError(f"{work_order.number} is {work_order.status}; spares can no longer be issued to it.")
    return obj.asset, {"ticket_id": ticket.id if ticket else None, "work_order_id": work_order.id if work_order else None}


def charge_price(part: Part, sp: StockPoint, unit_cost: Decimal) -> Decimal:
    price = Decimal(unit_cost) * (1 + Decimal(sp.markup_percent or 0) / 100)
    if part.mrp is not None:
        price = min(price, Decimal(part.mrp))
    return rate(price)


def issue(part: Part, sp: StockPoint, q: Decimal, *, ticket: Ticket | None = None,
          work_order: WorkOrder | None = None, note: str | None = None) -> list[StockMove]:
    asset, ref = _target(ticket, work_order)
    avail = available(part.id, sp.id, exclude=ref)
    if q > avail:
        raise RuleError({"qty": f"only {fmt_qty(avail)} {part.unit} of {part.code} available at {sp.name}"})
    left, moves = q, []
    for lot in lots(part.id, sp.id, usable_only=True):
        if left <= 0:
            break
        take = min(Decimal(lot.qty), left)
        lot.qty = Decimal(lot.qty) - take
        price = charge_price(part, sp, Decimal(lot.unit_cost))
        moves.append(_move("issue", part, sp, lot, -take, Decimal(lot.unit_cost), asset_id=asset.id, **ref,
                           charge_department_id=asset.department_id,
                           charge_amount=money(take * price) if asset.department_id else None, note=_note(note)))
        left -= take
    # Fulfil this job's reservation(s) for the part, oldest first
    left = q
    for r in db.session.execute(select(Reservation).where(
            Reservation.part_id == part.id, Reservation.stock_point_id == sp.id, Reservation.status == "open",
            Reservation.ticket_id == ref["ticket_id"] if ref["ticket_id"] else Reservation.work_order_id == ref["work_order_id"])
            .order_by(Reservation.id)).scalars():
        if left <= 0:
            break
        use = min(r.open_qty, left)
        r.issued_qty = Decimal(r.issued_qty) + use
        left -= use
        if r.open_qty <= 0:
            r.status = "fulfilled"
    return moves


def returned_qty(issue_move: StockMove) -> Decimal:
    v = db.session.execute(select(func.coalesce(func.sum(StockMove.qty), 0)).where(
        StockMove.returns_move_id == issue_move.id)).scalar_one()
    return Decimal(v)


def return_unused(issue_move: StockMove, q: Decimal, *, note: str | None = None) -> StockMove:
    if issue_move.kind != "issue":
        raise RuleError("Only an issue can be returned.")
    left = -Decimal(issue_move.qty) - returned_qty(issue_move)
    if q > left:
        raise RuleError({"qty": f"at most {fmt_qty(left)} can still be returned from this issue"})
    lot = issue_move.lot
    lot.qty = Decimal(lot.qty) + q
    share = (q / -Decimal(issue_move.qty)) if issue_move.qty else ZERO
    credit = -money(Decimal(issue_move.charge_amount) * share) if issue_move.charge_amount is not None else None
    return _move("return", issue_move.part, issue_move.stock_point, lot, q, Decimal(issue_move.unit_cost),
                 asset_id=issue_move.asset_id, ticket_id=issue_move.ticket_id, work_order_id=issue_move.work_order_id,
                 returns_move_id=issue_move.id, charge_department_id=issue_move.charge_department_id,
                 charge_amount=credit, note=_note(note) or "Unused, returned to stock")


# ----------------------------------------------------------------------------- reservations

def reserve(part: Part, sp: StockPoint, q: Decimal, *, ticket: Ticket | None = None,
            work_order: WorkOrder | None = None) -> Reservation:
    _, ref = _target(ticket, work_order)
    avail = available(part.id, sp.id)
    if q > avail:
        raise RuleError({"qty": f"only {fmt_qty(avail)} {part.unit} of {part.code} free to reserve at {sp.name}"})
    uid, _, _ = audit.actor()
    r = Reservation(part_id=part.id, stock_point_id=sp.id, qty=q, issued_qty=ZERO, status="open", created_by_id=uid, **ref)
    db.session.add(r)
    return r


def cancel_reservation(r: Reservation) -> None:
    if r.status != "open":
        raise RuleError("This reservation is not open.")
    r.status = "cancelled" if not r.issued_qty else "fulfilled"


def release_for(*, ticket: Ticket | None = None, work_order: WorkOrder | None = None) -> int:
    """When a job closes, its unused reservations are released."""
    stmt = select(Reservation).where(Reservation.status == "open")
    stmt = stmt.where(Reservation.ticket_id == ticket.id) if ticket else stmt.where(Reservation.work_order_id == work_order.id)
    n = 0
    for r in db.session.execute(stmt).scalars():
        cancel_reservation(r)
        n += 1
    return n


# ----------------------------------------------------------------------------- transfers / counts

def transfer(part: Part, src: StockPoint, dst: StockPoint, q: Decimal, *, note: str | None = None) -> list[StockMove]:
    if src.id == dst.id:
        raise RuleError({"to_stock_point_id": "choose a different stock point"})
    avail = available(part.id, src.id)
    if q > avail:
        raise RuleError({"qty": f"only {fmt_qty(avail)} {part.unit} free at {src.name}"})
    left, moves = q, []
    n = _note(note)
    for lot in lots(part.id, src.id, usable_only=True):
        if left <= 0:
            break
        take = min(Decimal(lot.qty), left)
        lot.qty = Decimal(lot.qty) - take
        moves.append(_move("transfer_out", part, src, lot, -take, Decimal(lot.unit_cost), note=n or f"To {dst.name}"))
        moves.append(receive(part, dst, take, unit_cost=lot.unit_cost, batch_no=lot.batch_no, expiry_date=lot.expiry_date,
                             note=n or f"From {src.name}", kind="transfer_in"))
        left -= take
    return moves


def adjust(lot: StockLot, counted: Decimal, *, reason: str) -> StockMove | None:
    """Physical count: set a lot to what was counted. The difference is a ledger entry."""
    reason = _note(reason)
    if not reason or len(reason) < 3:
        raise RuleError({"reason": "Give a reason for the adjustment."})
    delta = counted - Decimal(lot.qty)
    if delta == 0:
        return None
    lot.qty = counted
    return _move("adjust", lot.part, lot.stock_point, lot, delta, Decimal(lot.unit_cost), note=reason)


def set_level(part: Part, sp: StockPoint, *, bin: str | None, min_qty, reorder_qty, max_qty) -> StockLevel:
    lv = level(part.id, sp.id) or StockLevel(part_id=part.id, stock_point_id=sp.id)
    lv.bin = " ".join((bin or "").split())[:40] or None
    lv.min_qty = qty(min_qty or 0, field="min_qty", allow_zero=True)
    lv.reorder_qty = qty(reorder_qty or 0, field="reorder_qty", allow_zero=True)
    lv.max_qty = qty(max_qty, field="max_qty", allow_zero=True) if max_qty not in (None, "") else None
    if lv.max_qty is not None and lv.max_qty < lv.reorder_qty:
        raise RuleError({"max_qty": "must be at least the reorder level"})
    if lv.reorder_qty < lv.min_qty:
        raise RuleError({"reorder_qty": "must be at least the safety stock"})
    db.session.add(lv)
    return lv


# ----------------------------------------------------------------------------- job views

def moves_for(*, ticket: Ticket | None = None, work_order: WorkOrder | None = None, asset_id: int | None = None):
    stmt = select(StockMove).where(StockMove.kind.in_(["issue", "return"]))
    if ticket:
        stmt = stmt.where(StockMove.ticket_id == ticket.id)
    elif work_order:
        stmt = stmt.where(StockMove.work_order_id == work_order.id)
    else:
        stmt = stmt.where(StockMove.asset_id == asset_id)
    return list(db.session.execute(stmt.order_by(StockMove.id)).scalars())


def reservations_for(*, ticket: Ticket | None = None, work_order: WorkOrder | None = None):
    stmt = select(Reservation)
    stmt = stmt.where(Reservation.ticket_id == ticket.id) if ticket else stmt.where(Reservation.work_order_id == work_order.id)
    return list(db.session.execute(stmt.order_by(Reservation.id)).scalars())


def spares_cost(moves: list[StockMove]) -> Decimal:
    """Net cost of spares consumed (issues minus returns)."""
    return money(-sum((Decimal(m.value) for m in moves), ZERO))


def options_parts() -> list[tuple[int, str]]:
    return [(p.id, p.label) for p in db.session.execute(select(Part).where(Part.active.is_(True))
                                                       .order_by(func.lower(Part.code))).scalars()]


def options_points() -> list[tuple[int, str]]:
    return [(s.id, s.name) for s in db.session.execute(select(StockPoint).where(StockPoint.active.is_(True))
                                                      .order_by(func.lower(StockPoint.name))).scalars()]
