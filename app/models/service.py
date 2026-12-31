"""Phase 2: breakdown tickets (FR-12), PM / calibration / safety plans and work orders (FR-13),
AMC / CMC contracts (FR-14), incidents and recalls (FR-15)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Boolean, Column, Date, ForeignKey, Index, Integer, Numeric, String, Table, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..extensions import db
from .enums import IncidentKind, PlanType, Priority, TicketStatus
from .mixins import TimestampMixin, UTCDateTime, utcnow


class Ticket(TimestampMixin, db.Model):
    __tablename__ = "ticket"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    problem: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[str] = mapped_column(String(10), nullable=False, default=Priority.MEDIUM.value)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default=TicketStatus.OPEN.value, index=True)
    source: Mapped[str] = mapped_column(String(20), nullable=False, default="manual")  # scan / manual / pm_fail / recall
    reported_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    assigned_to_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    vendor: Mapped[str | None] = mapped_column(String(200))
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    assigned_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    waiting_since: Mapped[datetime | None] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    work_done: Mapped[str | None] = mapped_column(Text)
    parts: Mapped[str | None] = mapped_column(Text)
    cost: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    labour_minutes: Mapped[int | None] = mapped_column(Integer)  # FRS FR-6.5 TCO; falls back to repair time
    reporter_confirmed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incident.id"))

    # EAMS FRS FR-7.1 approval and QA gates
    approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    approved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    qa_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    qa_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    # FR-4.4 SLA: tier and deadlines fixed when the ticket is raised; waiting time extends resolution
    sla_tier: Mapped[str | None] = mapped_column(String(10))
    response_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    resolve_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    paused_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    escalation_level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    escalated_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # FR-4.3 / FR-4.5 codes and root-cause analysis
    symptom_id: Mapped[int | None] = mapped_column(ForeignKey("failure_code.id"))
    failure_mode_id: Mapped[int | None] = mapped_column(ForeignKey("failure_code.id"))
    cause_id: Mapped[int | None] = mapped_column(ForeignKey("failure_code.id"))
    remedy_id: Mapped[int | None] = mapped_column(ForeignKey("failure_code.id"))
    five_whys: Mapped[list | None] = mapped_column(JSON)
    fishbone: Mapped[dict | None] = mapped_column(JSON)
    capa_reference: Mapped[str | None] = mapped_column(String(100))

    asset = relationship("Asset")
    reported_by = relationship("User", foreign_keys=[reported_by_id])
    assigned_to = relationship("User", foreign_keys=[assigned_to_id])
    approved_by = relationship("User", foreign_keys=[approved_by_id])
    qa_by = relationship("User", foreign_keys=[qa_by_id])
    closed_by = relationship("User", foreign_keys=[closed_by_id])
    incident = relationship("Incident", foreign_keys=[incident_id])
    symptom = relationship("FailureCode", foreign_keys=[symptom_id])
    failure_mode = relationship("FailureCode", foreign_keys=[failure_mode_id])
    cause = relationship("FailureCode", foreign_keys=[cause_id])
    remedy = relationship("FailureCode", foreign_keys=[remedy_id])

    @property
    def status_enum(self) -> TicketStatus:
        return TicketStatus(self.status)

    @property
    def priority_label(self) -> str:
        return Priority(self.priority).label

    @property
    def response_minutes(self) -> int | None:
        """Time from report until an engineer started (or was assigned)."""
        t = self.started_at or self.assigned_at
        return int((t - self.opened_at).total_seconds() // 60) if t else None

    @property
    def repair_minutes(self) -> int | None:
        if not self.resolved_at:
            return None
        start = self.started_at or self.opened_at
        return int((self.resolved_at - start).total_seconds() // 60)

    @property
    def is_emergency(self) -> bool:
        return self.priority == Priority.CRITICAL.value

    @property
    def downtime_minutes(self) -> int | None:
        """Asset unavailable from report until resolved (still running if open)."""
        end = self.resolved_at or utcnow()
        return int((end - self.opened_at).total_seconds() // 60)


METER_KINDS = {"hours": "Operating hours", "cycles": "Cycles / shots", "km": "Kilometres"}
METER_UNITS = {"hours": "hours", "cycles": "cycles", "km": "km"}
PLAN_TRIGGERS = {"calendar": "Calendar", "meter": "Meter reading", "either": "Whichever comes first"}


class MaintenancePlan(TimestampMixin, db.Model):
    """A plan for one asset, or for every asset of a model (FR-13)."""
    __tablename__ = "maintenance_plan"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "name"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    plan_type: Mapped[str] = mapped_column(String(20), nullable=False, default=PlanType.PM.value)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"))
    frequency_value: Mapped[int | None] = mapped_column(Integer)  # blank for meter-only plans
    frequency_unit: Mapped[str] = mapped_column(String(10), nullable=False, default="months")  # days / months
    # FRS FR-4.1: calendar, meter (hours / cycles / km) or whichever comes first
    trigger: Mapped[str] = mapped_column(String(10), nullable=False, default="calendar", server_default="calendar")
    meter: Mapped[str | None] = mapped_column(String(20))
    meter_interval: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    checklist: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    measurements: Mapped[list | None] = mapped_column(JSON)  # [{name, unit, nominal, min, max}] (FRS FR-4.2, 5.1)
    team: Mapped[str] = mapped_column(String(30), nullable=False, default="biomedical")  # biomedical / it / vendor
    agency: Mapped[str | None] = mapped_column(String(200))
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    asset = relationship("Asset")
    model = relationship("AssetModel")

    @property
    def type_label(self) -> str:
        return PlanType(self.plan_type).label

    @property
    def frequency_label(self) -> str:
        cal = f"every {self.frequency_value} {self.frequency_unit}" if self.frequency_value else ""
        if self.trigger == "calendar" or not self.meter:
            return cal
        m = f"every {self.meter_interval.normalize():f} {METER_UNITS.get(self.meter, self.meter)}"
        return m if self.trigger == "meter" else f"{cal} or {m}, whichever first"

    @property
    def uses_meter(self) -> bool:
        return self.trigger in ("meter", "either") and bool(self.meter)


class WorkOrder(TimestampMixin, db.Model):
    __tablename__ = "work_order"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("maintenance_plan.id"), nullable=False)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    plan_type: Mapped[str] = mapped_column(String(20), nullable=False)
    due_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="open", index=True)  # open/done/cancelled
    completed_on: Mapped[date | None] = mapped_column(Date)
    completed_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    engineer_name: Mapped[str | None] = mapped_column(String(120))
    results: Mapped[dict | None] = mapped_column(JSON)   # {"checklist item": "pass" | "fail" | "na"}
    outcome: Mapped[str | None] = mapped_column(String(10))  # pass / fail
    certificate_no: Mapped[str | None] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text)
    next_due: Mapped[date | None] = mapped_column(Date)
    # FRS FR-5.1: readings against tolerances, reference standard, certificate expiry
    readings: Mapped[dict | None] = mapped_column(JSON)  # {name: {found, left, found_ok, left_ok}}
    out_of_tolerance: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    reference_asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"), index=True)
    reference_standard: Mapped[str | None] = mapped_column(String(200))
    reference_cert_no: Mapped[str | None] = mapped_column(String(100))
    reference_cert_expiry: Mapped[date | None] = mapped_column(Date)
    certificate_expires_on: Mapped[date | None] = mapped_column(Date)
    # FRS FR-4.1 meter triggers
    due_meter: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    meter_at_completion: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    due_reason: Mapped[str | None] = mapped_column(String(10))  # calendar / meter
    labour_minutes: Mapped[int | None] = mapped_column(Integer)  # FRS FR-6.5 TCO

    plan = relationship("MaintenancePlan")
    asset = relationship("Asset", foreign_keys=[asset_id])
    reference_asset = relationship("Asset", foreign_keys=[reference_asset_id])
    completed_by = relationship("User")
    __table_args__ = (Index("ix_work_order_plan_asset", "plan_id", "asset_id"),)

    @property
    def type_label(self) -> str:
        return PlanType(self.plan_type).label

    @property
    def done_on_time(self) -> bool | None:
        if self.status != "done" or not self.completed_on:
            return None
        return self.completed_on <= self.due_date


contract_assets = Table(
    "contract_asset", db.metadata,
    Column("contract_id", ForeignKey("contract.id", ondelete="CASCADE"), primary_key=True),
    Column("asset_id", ForeignKey("asset.id"), primary_key=True),
)


class Contract(TimestampMixin, db.Model):
    __tablename__ = "contract"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(60), nullable=False, unique=True)
    contract_type: Mapped[str] = mapped_column(String(10), nullable=False, default="AMC")  # AMC / CMC
    supplier_id: Mapped[int] = mapped_column(ForeignKey("supplier.id"), nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    value: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    visits_per_year: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    response_hours: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    supplier = relationship("Supplier")
    assets = relationship("Asset", secondary=contract_assets, lazy="selectin", order_by="Asset.tag")
    visits = relationship("ContractVisit", order_by="ContractVisit.visit_date.desc()", cascade="all, delete-orphan")


class ContractVisit(db.Model):
    __tablename__ = "contract_visit"
    __audit__ = True
    id: Mapped[int] = mapped_column(primary_key=True)
    contract_id: Mapped[int] = mapped_column(ForeignKey("contract.id", ondelete="CASCADE"), nullable=False, index=True)
    visit_date: Mapped[date] = mapped_column(Date, nullable=False)
    engineer: Mapped[str | None] = mapped_column(String(120))
    notes: Mapped[str | None] = mapped_column(Text)
    recorded_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))


class Incident(TimestampMixin, db.Model):
    __tablename__ = "incident"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False, default=IncidentKind.FAULT.value)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100))  # manufacturer recall no. / FSCA
    description: Mapped[str] = mapped_column(Text, nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False, default=Priority.MEDIUM.value)
    occurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    root_cause: Mapped[str | None] = mapped_column(Text)
    corrective_action: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="open", index=True)  # open / closed
    make_id: Mapped[int | None] = mapped_column(ForeignKey("make.id"))
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"))
    serial_from: Mapped[str | None] = mapped_column(String(100))
    serial_to: Mapped[str | None] = mapped_column(String(100))
    reported_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    closure_approved_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    make = relationship("Make")
    model = relationship("AssetModel")
    reported_by = relationship("User", foreign_keys=[reported_by_id])
    closure_approved_by = relationship("User", foreign_keys=[closure_approved_by_id])
    units = relationship("IncidentAsset", back_populates="incident", cascade="all, delete-orphan",
                         order_by="IncidentAsset.id")

    @property
    def kind_label(self) -> str:
        return IncidentKind(self.kind).label

    @property
    def pending_units(self) -> int:
        return sum(1 for u in self.units if not u.action)


class IncidentAsset(db.Model):
    """One affected unit and what was done about it. A recall closes only when every
    unit has an action (FR-15 AC)."""
    __tablename__ = "incident_asset"
    __audit__ = True
    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incident.id", ondelete="CASCADE"), nullable=False, index=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    action: Mapped[str | None] = mapped_column(String(30))  # inspected_ok / repaired / replaced / removed / out_of_service
    action_note: Mapped[str | None] = mapped_column(Text)
    action_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    action_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    incident = relationship("Incident", back_populates="units")
    asset = relationship("Asset")
    action_by = relationship("User")
    __table_args__ = (Index("uq_incident_asset", "incident_id", "asset_id", unique=True),)


UNIT_ACTIONS = {"inspected_ok": "Inspected – not affected / OK", "repaired": "Corrected / repaired (field fix)",
                "replaced": "Replaced by manufacturer", "removed": "Removed from use",
                "out_of_service": "Marked out of service (pending fix)"}


class FailureCode(TimestampMixin, db.Model):
    """FR-4.3 / FR-4.5 controlled codes: symptoms (what the user saw), failure modes (how it
    failed), causes (why) and remedies (what fixed it)."""
    __tablename__ = "failure_code"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "name"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(15), nullable=False)  # symptom / failure_mode / cause / remedy
    code: Mapped[str] = mapped_column(String(20), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    asset_class: Mapped[str | None] = mapped_column(String(20))   # blank = any
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    merged_into_id: Mapped[int | None] = mapped_column(Integer)
    __table_args__ = (Index("uq_failure_code_kind_code_ci", "kind", text("lower(code)"), unique=True),)

    @property
    def label(self) -> str:
        return f"{self.code} — {self.name}"

    def __str__(self) -> str:
        return self.label


FAILURE_CODE_KINDS = {"symptom": "Symptom", "failure_mode": "Failure mode", "cause": "Cause", "remedy": "Remedy"}


class Signoff(db.Model):
    """FR-7.3 digital sign-off: who signed which step of a job, when and from where."""
    __tablename__ = "signoff"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    entity_type: Mapped[str] = mapped_column(String(20), nullable=False)   # ticket / work_order
    entity_id: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)          # technician / qa / custodian / supervisor
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id"), nullable=False)
    signed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    ip: Mapped[str | None] = mapped_column(String(64))

    user = relationship("User")
    __table_args__ = (Index("ix_signoff_entity", "entity_type", "entity_id"),)

    ROLE_LABELS = {"technician": "Technician", "qa": "QA verification", "custodian": "Custodian / user",
                   "supervisor": "Supervisor"}

    @property
    def role_label(self) -> str:
        return self.ROLE_LABELS.get(self.role, self.role)


OOT_DECISIONS = {"pending": "Pending review", "no_impact": "No impact", "repeat": "Repeat / re-test",
                 "recall": "Recall / notify", "accepted": "Accepted with justification"}
OOT_IMPACT_KINDS = {"calibration": "Calibration performed with this standard", "usage": "Clinical / process use",
                    "procedure": "Procedure", "batch": "Lot / batch", "other": "Other"}


class OotInvestigation(TimestampMixin, db.Model):
    """FRS FR-5.2: an out-of-tolerance finding and the review of everything done since the last pass."""
    __tablename__ = "oot_investigation"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))
    detected_on: Mapped[date] = mapped_column(Date, nullable=False)
    last_pass_on: Mapped[date | None] = mapped_column(Date)
    findings: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open", index=True)  # open / closed
    conclusion: Mapped[str | None] = mapped_column(Text)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incident.id"))
    closed_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    asset = relationship("Asset")
    work_order = relationship("WorkOrder")
    incident = relationship("Incident")
    closed_by = relationship("User")
    impacts = relationship("OotImpact", back_populates="investigation", order_by="OotImpact.id",
                           cascade="all, delete-orphan")

    @property
    def pending(self) -> int:
        return sum(1 for i in self.impacts if i.decision == "pending")


class OotImpact(db.Model):
    __tablename__ = "oot_impact"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    investigation_id: Mapped[int] = mapped_column(ForeignKey("oot_investigation.id", ondelete="CASCADE"),
                                                  nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(15), nullable=False)
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"))
    reference: Mapped[str | None] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(Text, nullable=False)
    decision: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    note: Mapped[str | None] = mapped_column(Text)
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    investigation = relationship("OotInvestigation", back_populates="impacts")
    work_order = relationship("WorkOrder")
    asset = relationship("Asset")
    decided_by = relationship("User")

    @property
    def kind_label(self) -> str:
        return OOT_IMPACT_KINDS.get(self.kind, self.kind)

    @property
    def decision_label(self) -> str:
        return OOT_DECISIONS.get(self.decision, self.decision)


class MeterReading(db.Model):
    """FRS FR-4.1: operating hours, cycles or km logged against an asset. Never decreases except on a
    recorded meter reset (meter replaced or rolled over)."""
    __tablename__ = "meter_reading"
    __audit__ = True

    id: Mapped[int] = mapped_column(primary_key=True)
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False)
    meter: Mapped[str] = mapped_column(String(20), nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    read_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    source: Mapped[str] = mapped_column(String(15), nullable=False, default="manual")  # manual / work_order / api
    reset: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    note: Mapped[str | None] = mapped_column(String(300))
    user_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))
    work_order_id: Mapped[int | None] = mapped_column(ForeignKey("work_order.id"))

    asset = relationship("Asset")
    user = relationship("User")
    __table_args__ = (Index("ix_meter_reading_asset_meter", "asset_id", "meter", "read_at"),)

    @property
    def meter_label(self) -> str:
        return METER_KINDS.get(self.meter, self.meter)


DOC_KINDS = {"manual": "Manual", "sop": "SOP", "wi": "Work instruction", "drawing": "Drawing",
             "certificate": "Certificate", "other": "Other"}


class DocumentLink(TimestampMixin, db.Model):
    """FRS FR-1.3 / 9.1 DMS: a link to a controlled document, for a model or one asset. Adding a new
    revision of the same title supersedes the old link, which is kept for the record."""
    __tablename__ = "document_link"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "title"

    id: Mapped[int] = mapped_column(primary_key=True)
    model_id: Mapped[int | None] = mapped_column(ForeignKey("asset_model.id"), index=True)
    asset_id: Mapped[int | None] = mapped_column(ForeignKey("asset.id"), index=True)
    kind: Mapped[str] = mapped_column(String(15), nullable=False, default="manual")
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    url: Mapped[str] = mapped_column(String(500), nullable=False)
    revision: Mapped[str | None] = mapped_column(String(30))
    superseded_by_id: Mapped[int | None] = mapped_column(ForeignKey("document_link.id"))
    added_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))

    added_by = relationship("User")

    @property
    def kind_label(self) -> str:
        return DOC_KINDS.get(self.kind, self.kind)


CLAIM_STATUSES = {"open": "Logged with vendor", "attended": "Vendor attended", "resolved": "Resolved",
                  "rejected": "Rejected by vendor", "closed": "Closed"}


class ServiceClaim(TimestampMixin, db.Model):
    """FRS FR-5.3: a claim made under warranty or an AMC / CMC, with the vendor's response."""
    __tablename__ = "service_claim"
    __audit__ = True
    __audit_exclude__ = {"updated_at"}
    __audit_label__ = "number"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), nullable=False, unique=True)
    basis: Mapped[str] = mapped_column(String(10), nullable=False)  # warranty / contract
    asset_id: Mapped[int] = mapped_column(ForeignKey("asset.id"), nullable=False, index=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("supplier.id"), nullable=False, index=True)
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contract.id"), index=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("ticket.id"))
    description: Mapped[str] = mapped_column(Text, nullable=False)
    vendor_reference: Mapped[str | None] = mapped_column(String(100))
    logged_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, default=utcnow)
    attended_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="open", index=True)
    amount_claimed: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    amount_recovered: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    outcome_note: Mapped[str | None] = mapped_column(Text)
    logged_by_id: Mapped[int | None] = mapped_column(ForeignKey("app_user.id"))

    asset = relationship("Asset")
    supplier = relationship("Supplier")
    contract = relationship("Contract")
    ticket = relationship("Ticket")
    logged_by = relationship("User")

    @property
    def status_label(self) -> str:
        return CLAIM_STATUSES.get(self.status, self.status)

    @property
    def response_hours(self) -> float | None:
        if self.attended_at is None:
            return None
        return round((self.attended_at - self.logged_at).total_seconds() / 3600, 1)

    @property
    def response_met(self) -> bool | None:
        """Against the contract's response time; None when there is no SLA or no response yet."""
        if self.contract is None or not self.contract.response_hours:
            return None
        if self.attended_at is None:
            return False if (utcnow() - self.logged_at).total_seconds() / 3600 > self.contract.response_hours else None
        return self.response_hours <= self.contract.response_hours
