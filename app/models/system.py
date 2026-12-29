"""Audit trail, imports, settings and privacy requests."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, BigInteger, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .enums import ImportStatus, PrivacyRequestStatus
from .mixins import TimestampMixin, UTCDateTime, utcnow

JSONType = JSON().with_variant(JSONB(), "postgresql")


class AuditEntry(db.Model):
    """FR-24. Written by the application only; no route edits or deletes it, and on
    PostgreSQL a trigger rejects UPDATE and DELETE outright."""
    __tablename__ = "audit_entry"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    user_id: Mapped[int | None] = mapped_column(Integer)  # no FK: entry must outlive anything
    username: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(40), nullable=False)  # create/update/login.failed/export...
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(40))
    entity_label: Mapped[str | None] = mapped_column(String(200))
    summary: Mapped[str | None] = mapped_column(Text)
    changes: Mapped[dict | None] = mapped_column(JSONType)  # {"field": [old, new]}
    context: Mapped[dict | None] = mapped_column(JSONType)  # {"import_batch": 12, "path": "/assets/3"}

    __table_args__ = (
        Index("ix_audit_entry_at", "at"),
        Index("ix_audit_entry_entity", "entity_type", "entity_id"),
        Index("ix_audit_entry_user", "user_id"),
        Index("ix_audit_entry_action", "action"),
    )


class ImportBatch(TimestampMixin, db.Model):
    __tablename__ = "import_batch"
    id: Mapped[int] = mapped_column(primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=ImportStatus.PREVIEW.value)
    overwrite_blanks: Mapped[bool] = mapped_column(default=False, nullable=False)
    uploaded_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    committed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    counts: Mapped[dict | None] = mapped_column(JSONType)
    headers: Mapped[list | None] = mapped_column(JSONType)

    uploaded_by = relationship("User")
    rows = relationship("ImportRow", back_populates="batch", order_by="ImportRow.line_no",
                        cascade="all, delete-orphan", lazy="dynamic")


class ImportRow(db.Model):
    __tablename__ = "import_row"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("import_batch.id", ondelete="CASCADE"), nullable=False, index=True)
    line_no: Mapped[int] = mapped_column(Integer, nullable=False)
    raw: Mapped[dict] = mapped_column(JSONType, nullable=False)
    action: Mapped[str | None] = mapped_column(String(20))
    errors: Mapped[list | None] = mapped_column(JSONType)
    warnings: Mapped[list | None] = mapped_column(JSONType)
    changes: Mapped[dict | None] = mapped_column(JSONType)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))

    batch = relationship("ImportBatch", back_populates="rows")


class Setting(db.Model):
    __tablename__ = "setting"
    __audit__ = True
    __audit_label__ = "key"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text)


class PrivacyRequest(TimestampMixin, db.Model):
    """FR-25: every request to see, correct or erase personal data is recorded."""
    __tablename__ = "privacy_request"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}

    id: Mapped[int] = mapped_column(primary_key=True)
    request_type: Mapped[str] = mapped_column(String(20), nullable=False)
    requester_name: Mapped[str] = mapped_column(String(120), nullable=False)
    subject_name: Mapped[str] = mapped_column(String(120), nullable=False)
    details: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=PrivacyRequestStatus.OPEN.value)
    received_by_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    handled_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    outcome: Mapped[str | None] = mapped_column(Text)
    records_affected: Mapped[int | None] = mapped_column(Integer)

    received_by = relationship("User", foreign_keys=[received_by_id])
    handled_by = relationship("User", foreign_keys=[handled_by_id])
