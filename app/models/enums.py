"""Controlled vocabularies. Stored as plain strings (not native DB enums) so adding a
value later needs no ALTER TYPE migration."""
from enum import StrEnum


class Role(StrEnum):
    ADMIN = "admin"
    STORE = "store_manager"
    BIOMED = "biomedical_engineer"
    IT = "it_engineer"
    INCHARGE = "department_incharge"
    STAFF = "floor_staff"
    FINANCE = "finance"
    AUDITOR = "auditor"
    PLANNER = "maintenance_planner"   # EAMS FRS: maintenance planner / supervisor
    QA = "qa_engineer"                # EAMS FRS: calibration / QA engineer

    @property
    def label(self) -> str:
        return ROLE_LABELS[self]


ROLE_LABELS = {
    Role.ADMIN: "System Admin",
    Role.STORE: "Store / Asset Manager",
    Role.BIOMED: "Biomedical Engineer",
    Role.IT: "IT Engineer",
    Role.INCHARGE: "Department In-charge",
    Role.STAFF: "Floor Staff",
    Role.FINANCE: "Finance",
    Role.AUDITOR: "Quality / Auditor",
    Role.PLANNER: "Maintenance Planner / Supervisor",
    Role.QA: "Calibration / QA Engineer",
}


class AssetStatus(StrEnum):
    PENDING_COMMISSIONING = "pending_commissioning"  # received on a GRN, held in CWIP (FRS FR-2.2)
    IN_STORE = "in_store"
    IN_USE = "in_use"
    IN_TRANSIT = "in_transit"
    IDLE = "idle"  # FRS lifecycle: Idle / Standby
    UNDER_MAINTENANCE = "under_maintenance"
    OUT_OF_SERVICE = "out_of_service"
    ON_HOLD = "on_hold"  # QA hold tag: quarantined pending calibration / OOT review (FRS FR-5.1)
    CONDEMNED = "condemned"
    DISPOSED = "disposed"
    MISSING = "missing"

    @property
    def label(self) -> str:
        return STATUS_LABELS[self]

    @property
    def is_alarm(self) -> bool:
        """Statuses that must show a red warning on scan (G14)."""
        return self in (AssetStatus.OUT_OF_SERVICE, AssetStatus.ON_HOLD, AssetStatus.CONDEMNED,
                        AssetStatus.DISPOSED, AssetStatus.MISSING)


STATUS_LABELS = {
    AssetStatus.PENDING_COMMISSIONING: "Pending commissioning (CWIP)",
    AssetStatus.IN_STORE: "In store",
    AssetStatus.IN_USE: "Allocated / In use",
    AssetStatus.IN_TRANSIT: "In transit",
    AssetStatus.IDLE: "Idle / Standby",
    AssetStatus.UNDER_MAINTENANCE: "Under maintenance",
    AssetStatus.OUT_OF_SERVICE: "Out of service (unsafe)",
    AssetStatus.ON_HOLD: "Quarantined / On hold (QA)",
    AssetStatus.CONDEMNED: "Condemned (awaiting disposal)",
    AssetStatus.DISPOSED: "Disposed",
    AssetStatus.MISSING: "Missing",
}


class AssetClass(StrEnum):
    """Which engineering team looks after a category. Drives role scope."""
    MEDICAL = "medical"
    IT = "it"
    FURNITURE = "furniture"
    ELECTRICAL = "electrical"
    VEHICLE = "vehicle"
    OTHER = "other"

    @property
    def label(self) -> str:
        return {"medical": "Medical equipment", "it": "IT"}.get(self.value, self.value.capitalize())


class Criticality(StrEnum):
    HIGH = "High"
    MEDIUM = "Medium"
    LOW = "Low"


class EventType(StrEnum):
    CREATED = "created"
    IMPORTED = "imported"
    MOVED = "moved"
    STATUS = "status_changed"
    LOCATION_SEEN = "location_seen"
    CORRECTION = "correction"
    TRANSFER = "transfer"
    TICKET = "ticket"
    WORK_ORDER = "work_order"
    VERIFIED = "verified"
    DISPOSAL = "disposal"
    RECALL = "recall"
    RECEIVED = "received"
    COMMISSIONED = "commissioned"
    COMPONENT = "component"

    @property
    def label(self) -> str:
        return {"created": "Registered", "imported": "Imported", "moved": "Moved",
                "status_changed": "Status changed", "location_seen": "Location update",
                "correction": "Correction", "transfer": "Transfer", "ticket": "Breakdown ticket",
                "work_order": "PM / calibration", "verified": "Physical verification",
                "disposal": "Disposal", "recall": "Recall / incident",
                "received": "Received on GRN", "commissioned": "Commissioning",
                "component": "Component installed / removed"}[self.value]


class PrivacyRequestType(StrEnum):
    ACCESS = "access"
    CORRECT = "correct"
    ERASE = "erase"


class PrivacyRequestStatus(StrEnum):
    OPEN = "open"
    COMPLETED = "completed"
    REJECTED = "rejected"


class ImportStatus(StrEnum):
    PREVIEW = "preview"
    COMMITTED = "committed"
    CANCELLED = "cancelled"


class ImportAction(StrEnum):
    ADD = "add"
    CHANGE = "change"
    UNCHANGED = "unchanged"
    REJECT = "reject"


class TicketStatus(StrEnum):
    """EAMS FRS FR-7.1 work-order lifecycle. Stored values predate the FRS; labels follow it:
    Requested -> Approved -> Assigned -> In progress -> Pending parts / vendor -> Completed
    -> QA verified -> Closed."""
    OPEN = "open"
    APPROVED = "approved"
    ASSIGNED = "assigned"
    IN_PROGRESS = "in_progress"
    WAITING = "waiting"
    RESOLVED = "resolved"
    QA_VERIFIED = "qa_verified"
    CLOSED = "closed"

    @property
    def label(self) -> str:
        return {"open": "Requested", "approved": "Approved", "assigned": "Assigned", "in_progress": "In progress",
                "waiting": "Pending parts / vendor", "resolved": "Completed", "qa_verified": "QA verified",
                "closed": "Closed"}[self.value]

    @property
    def active(self) -> bool:
        return self not in (TicketStatus.RESOLVED, TicketStatus.QA_VERIFIED, TicketStatus.CLOSED)


class Priority(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def label(self) -> str:
        return self.value.capitalize()


class PlanType(StrEnum):
    PM = "pm"
    CALIBRATION = "calibration"
    SAFETY = "safety"

    @property
    def label(self) -> str:
        return {"pm": "Preventive maintenance", "calibration": "Calibration", "safety": "Electrical safety check"}[self.value]


class IncidentKind(StrEnum):
    FAULT = "fault"
    SAFETY = "safety"
    RECALL = "recall"

    @property
    def label(self) -> str:
        return {"fault": "Technical fault", "safety": "Safety incident", "recall": "Manufacturer recall"}[self.value]


class TransferStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    RETURNED = "returned"


class DisposalStatus(StrEnum):
    REQUESTED = "requested"
    APPROVED = "approved"
    REJECTED = "rejected"
    DISPOSED = "disposed"


class GrnStatus(StrEnum):
    DRAFT = "draft"
    POSTED = "posted"
    CANCELLED = "cancelled"

    @property
    def label(self) -> str:
        return self.value.capitalize()
