"""Phase 3: transfers (FR-09), physical verification (FR-10), disposal (FR-11),
attachments (FR-08), alert acknowledgements (FR-19), closed financial years (FR-20)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, Boolean, Date, ForeignKey, Index, Integer, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .enums import DisposalStatus, TransferStatus
from .mixins import TimestampMixin, UTCDateTime, utcnow


class Transfer(TimestampMixin, db.Model):
    __tablename__ = "transfer"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    from_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    from_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    from_status: Mapped[str] = mapped_column(String(30), nullable=False)
    to_department_id: Mapped[int] = mapped_column(ForeignKey("department.id"), nullable=False, index=True)
    to_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    receiver_name: Mapped[str | None] = mapped_column(String(120))
    is_loan: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    return_due: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=TransferStatus.PENDING.value, index=True)
    requested_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    decision_note: Mapped[str | None] = mapped_column(Text)
    returned_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    asset = relationship("Asset")
    from_department = relationship("Department", foreign_keys=[from_department_id])
    to_department = relationship("Department", foreign_keys=[to_department_id])
    from_location = relationship("Location", foreign_keys=[from_location_id])
    to_location = relationship("Location", foreign_keys=[to_location_id])
    requested_by = relationship("User", foreign_keys=[requested_by_id])
    decided_by = relationship("User", foreign_keys=[decided_by_id])


class Verification(TimestampMixin, db.Model):
    """A physical stock check of one department or location. Frozen on sign-off."""
    __tablename__ = "verification"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}

    id: Mapped[int] = mapped_column(primary_key=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    started_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="open")  # open / signed_off
    signed_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    signed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    remarks: Mapped[str | None] = mapped_column(Text)
    frozen_result: Mapped[dict | None] = mapped_column(JSON)  # snapshot of the three groups at sign-off

    department = relationship("Department")
    location = relationship("Location")
    started_by = relationship("User", foreign_keys=[started_by_id])
    signed_by = relationship("User", foreign_keys=[signed_by_id])
    scans = relationship("VerificationScan", back_populates="verification", order_by="VerificationScan.id",
                         cascade="all, delete-orphan")

    @property
    def scope_label(self) -> str:
        return self.location.name if self.location else (self.department.name if self.department else "")


class VerificationScan(db.Model):
    __tablename__ = "verification_scan"
    id: Mapped[int] = mapped_column(primary_key=True)
    verification_id: Mapped[int] = mapped_column(ForeignKey("verification.id", ondelete="CASCADE"), nullable=False, index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False)
    scanned_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    scanned_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    result: Mapped[str] = mapped_column(String(12), nullable=False)  # found / elsewhere

    verification = relationship("Verification", back_populates="scans")
    asset = relationship("Asset")
    scanned_by = relationship("User")
    __table_args__ = (Index("uq_verification_scan", "verification_id", "asset_id", unique=True),)


class Disposal(TimestampMixin, db.Model):
    __tablename__ = "disposal"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    engineer_assessment: Mapped[str] = mapped_column(Text, nullable=False)
    book_value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    finance_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=DisposalStatus.REQUESTED.value, index=True)
    requested_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    decision_note: Mapped[str | None] = mapped_column(Text)
    method: Mapped[str | None] = mapped_column(String(30))  # scrap / auction / buy-back / donation / return to vendor
    disposal_date: Mapped[date | None] = mapped_column(Date)
    value_realised: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    buyer: Mapped[str | None] = mapped_column(String(200))
    data_wipe_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    data_wipe_note: Mapped[str | None] = mapped_column(Text)
    completed_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))

    asset = relationship("Asset")
    requested_by = relationship("User", foreign_keys=[requested_by_id])
    approved_by = relationship("User", foreign_keys=[approved_by_id])
    completed_by = relationship("User", foreign_keys=[completed_by_id])


class Attachment(db.Model):
    """FR-08. A replaced file keeps its earlier version (superseded_by_id set)."""
    __tablename__ = "attachment"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(30), nullable=False)
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)  # invoice / warranty / manual / certificate / contract / photo / other
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    stored_name: Mapped[str] = mapped_column(String(100), nullable=False)
    mime: Mapped[str] = mapped_column(String(50), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    superseded_by_id: Mapped[int | None] = mapped_column(Integer)
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)

    uploaded_by = relationship("User")
    __table_args__ = (Index("ix_attachment_entity", "entity_type", "entity_id"),)


class AlertAck(db.Model):
    __tablename__ = "alert_ack"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    alert_key: Mapped[str] = mapped_column(String(120), nullable=False)
    acked_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    __table_args__ = (Index("uq_alert_ack", "user_id", "alert_key", unique=True),)


class FinancialYearClose(db.Model):
    """FR-20: once Finance closes a year its depreciation figures are frozen."""
    __tablename__ = "financial_year_close"
    __audit__ = True
    id: Mapped[int] = mapped_column(primary_key=True)
    fy_start_year: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)  # 2025 => FY 2025-26
    closed_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    closed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    closed_by = relationship("User")


SWAP_REASONS = {"calibration": "Calibration", "repair": "Repair", "pm": "Preventive maintenance", "other": "Other"}


class Swap(TimestampMixin, db.Model):
    """FRS FR-3.2: a stand-in unit covers for a primary asset away for calibration or repair. Both
    assignments are recorded so they can be restored automatically."""
    __tablename__ = "swap"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    primary_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    standin_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(15), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    due_back: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="active", index=True)  # active / restored
    primary_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    primary_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    standin_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    standin_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("ticket.id"))
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))
    started_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    restored_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    restored_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    primary = relationship("Asset", foreign_keys=[primary_id])
    standin = relationship("Asset", foreign_keys=[standin_id])
    primary_department = relationship("Department", foreign_keys=[primary_department_id])
    primary_location = relationship("Location", foreign_keys=[primary_location_id])
    standin_department = relationship("Department", foreign_keys=[standin_department_id])
    standin_location = relationship("Location", foreign_keys=[standin_location_id])
    ticket = relationship("Ticket")
    work_order = relationship("WorkOrder")
    started_by = relationship("User", foreign_keys=[started_by_id])
    restored_by = relationship("User", foreign_keys=[restored_by_id])

    @property
    def reason_label(self) -> str:
        return SWAP_REASONS.get(self.reason, self.reason)
