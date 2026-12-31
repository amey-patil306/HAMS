"""EAMS FRS FR-4.6 / 4.7: telemetry from IoT / SCADA / BMS gateways and threshold rules."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, ForeignKey, Index, Integer, Numeric, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .mixins import TimestampMixin, UTCDateTime, utcnow


class ApiKey(TimestampMixin, db.Model):
    """A machine credential for the REST API. Only a SHA-256 hash is stored; the key is shown once."""
    __tablename__ = "api_key"
    __audit__ = True
    __audit_exclude__ = {"updated_at", "last_used_at", "key_hash"}
    __audit_label__ = "name"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    prefix: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    scopes: Mapped[str] = mapped_column(String(100), nullable=False, default="telemetry")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    created_by = relationship("User")


class TelemetryReading(db.Model):
    __tablename__ = "telemetry_reading"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False)
    metric: Mapped[str] = mapped_column(String(30), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False)
    unit: Mapped[str | None] = mapped_column(String(15))
    at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    api_key_id: Mapped[int | None] = mapped_column(ForeignKey("api_key.id"))

    __table_args__ = (Index("ix_telemetry_reading_asset_metric_at", "asset_id", "metric", "at"),)


class TelemetryRule(TimestampMixin, db.Model):
    """Raise an alert, or a draft work order, when a metric stays outside its limits for N readings."""
    __tablename__ = "telemetry_rule"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "name"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"), index=True)
    metric: Mapped[str] = mapped_column(String(30), nullable=False)
    min_value: Mapped[Decimal | None] = mapped_column(Numeric(16, 4))
    max_value: Mapped[Decimal | None] = mapped_column(Numeric(16, 4))
    persist_count: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    action: Mapped[str] = mapped_column(String(12), nullable=False, default="alert")  # alert / work_order
    priority: Mapped[str] = mapped_column(String(10), nullable=False, default="high")
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))

    model = relationship("AssetModel")
    asset = relationship("Asset")

    @property
    def limits_label(self) -> str:
        lo = f"{self.min_value.normalize():f}" if self.min_value is not None else "—"
        hi = f"{self.max_value.normalize():f}" if self.max_value is not None else "—"
        return f"{lo} to {hi}"


class TelemetryBreach(db.Model):
    __tablename__ = "telemetry_breach"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    rule_id: Mapped[int] = mapped_column(ForeignKey("telemetry_rule.id"), nullable=False, index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_value: Mapped[Decimal] = mapped_column(Numeric(16, 4), nullable=False)
    last_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open", index=True)  # open / cleared
    cleared_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("ticket.id"))

    rule = relationship("TelemetryRule")
    asset = relationship("Asset")
    ticket = relationship("Ticket")
