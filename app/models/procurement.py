"""EAMS FRS slice 1: goods received notes (FR-2.1), capital work in progress (FR-2.2) and
the commissioning checklist that releases an asset into service (FR-2.3)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Date, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .enums import GrnStatus
from .mixins import TimestampMixin, UTCDateTime


class Grn(TimestampMixin, db.Model):
    """One supplier delivery. Editable while draft; posting creates the assets and freezes it."""
    __tablename__ = "grn"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=GrnStatus.DRAFT.value, index=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("supplier.id"), nullable=False)
    grn_date: Mapped[date] = mapped_column(Date, nullable=False)
    po_number: Mapped[str | None] = mapped_column(String(60))
    invoice_number: Mapped[str | None] = mapped_column(String(60))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    # "exclusive": unit prices are before GST; "inclusive": unit prices already include GST.
    tax_mode: Mapped[str] = mapped_column(String(10), nullable=False, default="exclusive")
    # When input-tax credit can be claimed, GST is recoverable and is not part of asset cost.
    itc_claimable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    freight: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    installation: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False, default=0)
    invoice_total: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))  # as printed, to reconcile
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))  # where goods were received
    stock_point_id: Mapped[int | None] = mapped_column(ForeignKey("stock_point.id"))  # consumables go here
    notes: Mapped[str | None] = mapped_column(Text)
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    posted_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    posted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    supplier = relationship("Supplier")
    department = relationship("Department")
    location = relationship("Location")
    stock_point = relationship("StockPoint")
    created_by = relationship("User", foreign_keys=[created_by_id])
    posted_by = relationship("User", foreign_keys=[posted_by_id])
    lines = relationship("GrnLine", back_populates="grn", order_by="GrnLine.line_no",
                         cascade="all, delete-orphan")

    @property
    def status_label(self) -> str:
        return GrnStatus(self.status).label

    @property
    def is_draft(self) -> bool:
        return self.status == GrnStatus.DRAFT.value


class GrnLine(db.Model):
    __tablename__ = "grn_line"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    grn_id: Mapped[int] = mapped_column(ForeignKey("grn.id", ondelete="CASCADE"), nullable=False, index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False, default="asset")  # asset / consumable
    description: Mapped[str] = mapped_column(String(200), nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    sub_category_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    make_id: Mapped[int | None] = mapped_column(ForeignKey("make.id"))
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"))
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    tax_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=0)
    warranty_months: Mapped[int | None] = mapped_column(Integer)
    serials: Mapped[list | None] = mapped_column(JSON)  # one per unit, in order, for asset lines
    # Consumable lines post to stock (slice 2)
    part_id: Mapped[int | None] = mapped_column(ForeignKey("part.id"))
    batch_no: Mapped[str | None] = mapped_column(String(60))
    expiry_date: Mapped[date | None] = mapped_column(Date)

    grn = relationship("Grn", back_populates="lines")
    category = relationship("Category", foreign_keys=[category_id])
    sub_category = relationship("Category", foreign_keys=[sub_category_id])
    make = relationship("Make")
    model = relationship("AssetModel")
    part = relationship("Part")
    assets = relationship("Asset", back_populates="grn_line", order_by="Asset.id")

    @property
    def is_asset(self) -> bool:
        return self.kind == "asset"


class Commissioning(db.Model):
    """Every commissioning attempt, passed or failed, is kept. A pass releases the asset
    from CWIP, fixes its capitalisation date and starts depreciation."""
    __tablename__ = "commissioning"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    commissioned_on: Mapped[date] = mapped_column(Date, nullable=False)
    results: Mapped[dict] = mapped_column(JSON, nullable=False)  # {"check key": "pass" | "fail" | "na"}
    baseline_readings: Mapped[str] = mapped_column(Text, nullable=False)
    no_warranty_reason: Mapped[str | None] = mapped_column(Text)
    remarks: Mapped[str | None] = mapped_column(Text)
    outcome: Mapped[str] = mapped_column(String(10), nullable=False)  # pass / fail
    performed_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    performed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    asset = relationship("Asset")
    performed_by = relationship("User")
    __table_args__ = (Index("ix_commissioning_asset_at", "asset_id", "performed_at"),)
