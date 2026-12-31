"""Controlled master lists (FR-04). Forms and imports pick only from these."""
from __future__ import annotations

from decimal import Decimal

from sqlalchemy import JSON, Boolean, ForeignKey, Index, Integer, Numeric, String, event, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .enums import AssetClass
from .mixins import TimestampMixin


class MasterMixin(TimestampMixin):
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "name"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # When a duplicate is merged away it is kept (for history) but points at the survivor.
    merged_into_id: Mapped[int | None] = mapped_column(Integer)

    def __str__(self) -> str:
        return self.name


class Department(MasterMixin, db.Model):
    __tablename__ = "department"
    code: Mapped[str | None] = mapped_column(String(20))
    incharge_name: Mapped[str | None] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(30))
    __table_args__ = (Index("uq_department_name_ci", text("lower(name)"), unique=True),)


class Location(MasterMixin, db.Model):
    """Building > floor > ward > room. `name` is derived from the parts."""
    __tablename__ = "location"
    building: Mapped[str] = mapped_column(String(100), nullable=False)
    floor: Mapped[str | None] = mapped_column(String(50))
    ward: Mapped[str | None] = mapped_column(String(100))
    room: Mapped[str | None] = mapped_column(String(100))
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    # FR-06 / G9: assets in a store location are "In store", elsewhere "In use".
    is_store: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    department = relationship("Department", lazy="joined")
    __table_args__ = (Index("uq_location_name_ci", text("lower(name)"), unique=True),)

    def compose_name(self) -> str:
        return " / ".join(p.strip() for p in (self.building, self.floor, self.ward, self.room) if p and p.strip())


@event.listens_for(Location, "before_insert")
@event.listens_for(Location, "before_update")
def _location_name(mapper, connection, target: Location):
    target.name = target.compose_name()


class Category(MasterMixin, db.Model):
    """A category, or a sub-category when parent_id is set."""
    __tablename__ = "category"
    code: Mapped[str | None] = mapped_column(String(20))  # used in auto tags: CHRC/<code>/0001
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    asset_class: Mapped[str] = mapped_column(String(20), nullable=False, default=AssetClass.OTHER.value)
    useful_life_years: Mapped[int | None] = mapped_column(Integer)
    default_criticality: Mapped[str | None] = mapped_column(String(10))
    # FR-20, set by Finance: SLM (straight line) or WDV (written-down value); residual as % of cost.
    depreciation_method: Mapped[str] = mapped_column(String(5), nullable=False, default="SLM")
    residual_percent: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    # EAMS FRS FR-6.4 Units-of-Production: which meter, and the units expected over the asset's life
    uop_meter: Mapped[str | None] = mapped_column(String(20))
    uop_total_units: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    # Asset fields that must be filled for this category, e.g. ["serial_no", "make_id"]
    required_fields: Mapped[list | None] = mapped_column(JSON, default=list)
    # Skills an engineer must hold to be assigned work on this category (EAMS FRS 9.1)
    required_skills: Mapped[list | None] = mapped_column(JSON, default=list)
    safety_critical: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    parent = relationship("Category", remote_side="Category.id", lazy="joined")
    __table_args__ = (Index("uq_category_parent_name_ci", text("coalesce(parent_id, 0)"), text("lower(name)"), unique=True),)

    @property
    def asset_class_enum(self) -> AssetClass:
        return AssetClass(self.asset_class)

    @property
    def full_name(self) -> str:
        return f"{self.parent.name} / {self.name}" if self.parent else self.name


class Make(MasterMixin, db.Model):
    __tablename__ = "make"
    __table_args__ = (Index("uq_make_name_ci", text("lower(name)"), unique=True),)


class AssetModel(MasterMixin, db.Model):
    __tablename__ = "asset_model"
    make_id: Mapped[int] = mapped_column(ForeignKey("make.id"), nullable=False)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("category.id"))
    default_criticality: Mapped[str | None] = mapped_column(String(10))
    useful_life_years: Mapped[int | None] = mapped_column(Integer)

    make = relationship("Make", lazy="joined")
    category = relationship("Category", lazy="joined")
    __table_args__ = (Index("uq_asset_model_make_name_ci", "make_id", text("lower(name)"), unique=True),)

    @property
    def full_name(self) -> str:
        return f"{self.make.name} {self.name}" if self.make else self.name


class Supplier(MasterMixin, db.Model):
    __tablename__ = "supplier"
    contact_person: Mapped[str | None] = mapped_column(String(120))
    phone: Mapped[str | None] = mapped_column(String(30))
    email: Mapped[str | None] = mapped_column(String(200))
    address: Mapped[str | None] = mapped_column(String(500))
    gstin: Mapped[str | None] = mapped_column(String(20))
    __table_args__ = (Index("uq_supplier_name_ci", text("lower(name)"), unique=True),)


class ImportAlias(TimestampMixin, db.Model):
    """Remembers how an imported spelling maps to a master (FR-23, G8):
    'PATHALOGY' -> Department 'Pathology'. Next import maps it automatically."""
    __tablename__ = "import_alias"
    __audit__ = True
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)
    raw_value: Mapped[str] = mapped_column(String(200), nullable=False)  # normalised (upper, single spaces)
    target_id: Mapped[int] = mapped_column(Integer, nullable=False)
    __table_args__ = (Index("uq_import_alias_kind_raw", "kind", "raw_value", unique=True),)
