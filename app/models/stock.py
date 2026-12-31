"""EAMS FRS slice 2: spare parts and consumables (FR-6.1, FR-6.2, FR-6.3).

Stock on hand lives in lots (part x stock point x batch/expiry). Every change to a lot is
also written to the append-only stock ledger, which is what costing and chargebacks read.
Reservations hold quantity against a ticket or work order without moving it."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Boolean, Date, ForeignKey, Index, Integer, Numeric, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .mixins import TimestampMixin, UTCDateTime, utcnow

QTY = Numeric(14, 3)   # parts can be counted in fractions (litres, metres)
MONEY = Numeric(14, 2)
RATE = Numeric(14, 4)  # unit costs keep extra precision


class StockPoint(TimestampMixin, db.Model):
    """A store, sub-store or trolley that holds spares."""
    __tablename__ = "stock_point"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "name"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    code: Mapped[str | None] = mapped_column(String(20))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    # FR-6.3: added to cost when issues are charged back to a department.
    markup_percent: Mapped[Decimal] = mapped_column(Numeric(6, 2), nullable=False, default=0)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    location = relationship("Location")
    department = relationship("Department")
    __table_args__ = (Index("uq_stock_point_name_ci", text("lower(name)"), unique=True),)

    def __str__(self) -> str:
        return self.name


class Part(TimestampMixin, db.Model):
    __tablename__ = "part"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "code"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    unit: Mapped[str] = mapped_column(String(20), nullable=False, default="nos")
    group: Mapped[str | None] = mapped_column("part_group", String(60))  # e.g. "Sensors", "Batteries"
    make_id: Mapped[int | None] = mapped_column(ForeignKey("make.id"))
    is_consumable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tracks_batch: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    tracks_expiry: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    standard_cost: Mapped[Decimal | None] = mapped_column(RATE)  # used when a receipt has no cost
    mrp: Mapped[Decimal | None] = mapped_column(MONEY)           # FR-6.3 price cap per unit
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    notes: Mapped[str | None] = mapped_column(Text)

    make = relationship("Make")
    __table_args__ = (Index("uq_part_code_ci", func.lower(code), unique=True),
                      Index("ix_part_name_ci", func.lower(name)))

    @property
    def label(self) -> str:
        return f"{self.code} — {self.name}"


class StockLevel(db.Model):
    """FR-6.1 per part and stock point: bin location and reorder rules."""
    __tablename__ = "stock_level"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("part.id"), nullable=False)
    stock_point_id: Mapped[int] = mapped_column(ForeignKey("stock_point.id"), nullable=False)
    bin: Mapped[str | None] = mapped_column(String(40))
    min_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=0)       # safety stock
    reorder_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=0)   # reorder point
    max_qty: Mapped[Decimal | None] = mapped_column(QTY)

    part = relationship("Part")
    stock_point = relationship("StockPoint")
    __table_args__ = (Index("uq_stock_level", "part_id", "stock_point_id", unique=True),)


class StockLot(db.Model):
    """Quantity on hand for one part at one stock point, per batch and expiry."""
    __tablename__ = "stock_lot"

    id: Mapped[int] = mapped_column(primary_key=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("part.id"), nullable=False)
    stock_point_id: Mapped[int] = mapped_column(ForeignKey("stock_point.id"), nullable=False)
    batch_no: Mapped[str | None] = mapped_column(String(60))
    expiry_date: Mapped[date | None] = mapped_column(Date)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=0)
    unit_cost: Mapped[Decimal] = mapped_column(RATE, nullable=False, default=0)
    received_on: Mapped[date | None] = mapped_column(Date)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    part = relationship("Part")
    stock_point = relationship("StockPoint")
    __mapper_args__ = {"version_id_col": version}  # two issues at once cannot both take the last unit
    __table_args__ = (Index("ix_stock_lot_part_point", "part_id", "stock_point_id"),
                      Index("ix_stock_lot_expiry", "expiry_date"))


class StockMove(db.Model):
    """Append-only stock ledger. qty is signed (+ in, - out). A mistake is reversed by a
    new move, never edited."""
    __tablename__ = "stock_move"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # receipt/issue/return/adjust/transfer_out/transfer_in
    part_id: Mapped[int] = mapped_column(ForeignKey("part.id"), nullable=False)
    stock_point_id: Mapped[int] = mapped_column(ForeignKey("stock_point.id"), nullable=False)
    lot_id: Mapped[int | None] = mapped_column(ForeignKey("stock_lot.id"))
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    unit_cost: Mapped[Decimal] = mapped_column(RATE, nullable=False, default=0)
    value: Mapped[Decimal] = mapped_column(MONEY, nullable=False, default=0)  # signed qty x cost
    # Where it went / came from
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("ticket.id"))
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))
    grn_line_id: Mapped[int | None] = mapped_column(ForeignKey("grn_line.id"))
    returns_move_id: Mapped[int | None] = mapped_column(ForeignKey("stock_move.id"))  # a return points at its issue
    # FR-6.3 chargeback: the cost centre billed and the amount after markup / MRP cap (signed)
    charge_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    charge_amount: Mapped[Decimal | None] = mapped_column(MONEY)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    note: Mapped[str | None] = mapped_column(Text)

    part = relationship("Part")
    stock_point = relationship("StockPoint")
    lot = relationship("StockLot")
    asset = relationship("Asset")
    ticket = relationship("Ticket")
    work_order = relationship("WorkOrder")
    charge_department = relationship("Department")
    user = relationship("User")
    __table_args__ = (Index("ix_stock_move_part_at", "part_id", "at"),
                      Index("ix_stock_move_asset", "asset_id"),
                      Index("ix_stock_move_ticket", "ticket_id"),
                      Index("ix_stock_move_work_order", "work_order_id"),
                      Index("ix_stock_move_returns", "returns_move_id"))

    KIND_LABELS = {"receipt": "Receipt", "issue": "Issue", "return": "Return", "adjust": "Adjustment",
                   "transfer_out": "Transfer out", "transfer_in": "Transfer in"}

    @property
    def kind_label(self) -> str:
        return self.KIND_LABELS.get(self.kind, self.kind)


class Reservation(TimestampMixin, db.Model):
    """FR-6.2: spares held for a planned ticket or work order."""
    __tablename__ = "reservation"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}

    id: Mapped[int] = mapped_column(primary_key=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("part.id"), nullable=False)
    stock_point_id: Mapped[int] = mapped_column(ForeignKey("stock_point.id"), nullable=False)
    qty: Mapped[Decimal] = mapped_column(QTY, nullable=False)
    issued_qty: Mapped[Decimal] = mapped_column(QTY, nullable=False, default=0)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("ticket.id"))
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="open", index=True)  # open/fulfilled/cancelled
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))

    part = relationship("Part")
    stock_point = relationship("StockPoint")
    ticket = relationship("Ticket")
    work_order = relationship("WorkOrder")
    created_by = relationship("User")
    __table_args__ = (Index("ix_reservation_part_point", "part_id", "stock_point_id"),)

    @property
    def open_qty(self) -> Decimal:
        return max(Decimal(self.qty) - Decimal(self.issued_qty), Decimal(0)) if self.status == "open" else Decimal(0)


class BomLine(TimestampMixin, db.Model):
    """FRS FR-1.3: recommended spare parts for every asset of a model, or for one asset."""
    __tablename__ = "bom_line"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}

    id: Mapped[int] = mapped_column(primary_key=True)
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"), index=True)
    part_id: Mapped[int] = mapped_column(ForeignKey("part.id"), nullable=False)
    qty: Mapped[Decimal] = mapped_column(Numeric(12, 3), nullable=False)
    note: Mapped[str | None] = mapped_column(String(200))

    model = relationship("AssetModel")
    asset = relationship("Asset")
    part = relationship("Part")
