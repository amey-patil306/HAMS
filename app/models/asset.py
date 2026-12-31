"""Asset register (FR-05) and the event history that records every status change (FR-06)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .enums import AssetStatus, EventType
from .mixins import TimestampMixin, UTCDateTime, utcnow


class Asset(TimestampMixin, db.Model):
    __tablename__ = "asset"
    __audit__ = True
    __audit_exclude__ = {"updated_at", "version"}
    __audit_label__ = "tag"

    id: Mapped[int] = mapped_column(primary_key=True)
    tag: Mapped[str] = mapped_column(String(60), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    category_id: Mapped[int] = mapped_column(ForeignKey("category.id"), nullable=False)
    sub_category_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    make_id: Mapped[int | None] = mapped_column(ForeignKey("make.id"))
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"))
    serial_no: Mapped[str | None] = mapped_column(String(100))
    supplier_id: Mapped[int | None] = mapped_column(ForeignKey("supplier.id"))

    # Financial
    po_number: Mapped[str | None] = mapped_column(String(60))
    invoice_number: Mapped[str | None] = mapped_column(String(60))
    invoice_date: Mapped[date | None] = mapped_column(Date)
    purchase_date: Mapped[date | None] = mapped_column(Date)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))  # exact rupees and paise
    funding_source: Mapped[str | None] = mapped_column(String(100))
    useful_life_years: Mapped[int | None] = mapped_column(Integer)
    # FRS FR-2.1/2.2: the GRN line it arrived on, and the day commissioning moved it out of CWIP.
    grn_line_id: Mapped[int | None] = mapped_column(ForeignKey("grn_line.id"), index=True)
    # EAMS FRS FR-1.3: sub-assembly / component installed in a parent asset
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"), index=True)
    capitalised_on: Mapped[date | None] = mapped_column(Date)

    # Technical
    installation_date: Mapped[date | None] = mapped_column(Date)
    warranty_start: Mapped[date | None] = mapped_column(Date)
    warranty_end: Mapped[date | None] = mapped_column(Date)
    criticality: Mapped[str | None] = mapped_column(String(10))
    rfid: Mapped[str | None] = mapped_column(String(100))
    computer_name: Mapped[str | None] = mapped_column(String(100))   # IT
    configuration: Mapped[str | None] = mapped_column(Text)          # IT
    regulatory_number: Mapped[str | None] = mapped_column(String(100))  # medical licence / registration

    # Placement and custody
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    custodian: Mapped[str | None] = mapped_column(String(120))       # personal data
    assigned_user: Mapped[str | None] = mapped_column(String(120))   # personal data (IT)
    remarks: Mapped[str | None] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(30), nullable=False, default=AssetStatus.IN_STORE.value)
    status_changed_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_seen_location: Mapped[str | None] = mapped_column(String(200))
    last_seen_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))

    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    import_batch_id: Mapped[int | None] = mapped_column(ForeignKey("import_batch.id"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    category = relationship("Category", foreign_keys=[category_id], lazy="joined")
    sub_category = relationship("Category", foreign_keys=[sub_category_id], lazy="joined")
    make = relationship("Make", lazy="joined")
    model = relationship("AssetModel", lazy="joined")
    supplier = relationship("Supplier", lazy="joined")
    department = relationship("Department", lazy="joined")
    location = relationship("Location", lazy="joined")
    last_seen_by = relationship("User", foreign_keys=[last_seen_by_id])
    created_by = relationship("User", foreign_keys=[created_by_id])
    grn_line = relationship("GrnLine", back_populates="assets")
    parent = relationship("Asset", remote_side="Asset.id", foreign_keys=[parent_id], back_populates="components")
    components = relationship("Asset", foreign_keys=[parent_id], back_populates="parent", order_by="Asset.tag")
    events = relationship("AssetEvent", back_populates="asset", order_by="AssetEvent.id.desc()",
                          lazy="dynamic")

    __mapper_args__ = {"version_id_col": version}  # optimistic locking: two editors can't silently overwrite
    __table_args__ = (
        Index("uq_asset_tag_ci", func.lower(tag), unique=True),  # FR-05: unique ignoring case
        Index("ix_asset_serial_ci", func.lower(serial_no)),
        Index("ix_asset_rfid", rfid),
        Index("ix_asset_status", status),
        Index("ix_asset_department", department_id),
        Index("ix_asset_category", category_id),
        Index("ix_asset_name_ci", func.lower(name)),
        Index("ix_asset_make_model_serial", make_id, model_id, func.lower(serial_no)),
    )

    @property
    def status_enum(self) -> AssetStatus:
        return AssetStatus(self.status)

    @property
    def status_label(self) -> str:
        return self.status_enum.label

    @property
    def asset_class(self) -> str | None:
        return self.category.asset_class if self.category else None

    def __repr__(self) -> str:
        return f"<Asset {self.tag}>"


class AssetEvent(db.Model):
    """Append-only history of where an asset went and what state it was in.
    A wrong entry is reversed by a new CORRECTION event, never edited or deleted."""
    __tablename__ = "asset_event"

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, nullable=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    from_status: Mapped[str | None] = mapped_column(String(30))
    to_status: Mapped[str | None] = mapped_column(String(30))
    from_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    to_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    from_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    to_location_id: Mapped[int | None] = mapped_column(ForeignKey("location.id"))
    person: Mapped[str | None] = mapped_column(String(120))  # received by / handed to (personal data)
    note: Mapped[str | None] = mapped_column(Text)
    corrects_event_id: Mapped[int | None] = mapped_column(ForeignKey("asset_event.id"))
    corrected_by_event_id: Mapped[int | None] = mapped_column(Integer)
    ip: Mapped[str | None] = mapped_column(String(64))

    asset = relationship("Asset", back_populates="events")
    user = relationship("User")
    from_department = relationship("Department", foreign_keys=[from_department_id])
    to_department = relationship("Department", foreign_keys=[to_department_id])
    from_location = relationship("Location", foreign_keys=[from_location_id])
    to_location = relationship("Location", foreign_keys=[to_location_id])

    @property
    def type_label(self) -> str:
        return EventType(self.event_type).label


class TagSequence(db.Model):
    """Last number used per tag prefix. Tags are never reused (FR-05)."""
    __tablename__ = "tag_sequence"
    prefix: Mapped[str] = mapped_column(String(60), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
