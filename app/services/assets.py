"""Asset register rules: validation (FR-05), tags, and the status model (FR-06).

Status is never typed in. It changes only through the recorded actions in this module,
each of which writes an AssetEvent (history) and, through the audit listener, an
AuditEntry with old and new values.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetEvent, AssetModel, AssetStatus, Category, Criticality, Department,
                      EventType, Location, Make, Supplier, TagSequence)
from ..models.mixins import utcnow
from . import audit

# ----------------------------------------------------------------------------- field catalogue

FIELD_LABELS = {
    "tag": "Asset tag", "name": "Asset name", "category_id": "Category", "sub_category_id": "Sub-category",
    "make_id": "Make", "model_id": "Model", "serial_no": "Serial number", "supplier_id": "Supplier",
    "po_number": "Purchase order", "invoice_number": "Invoice number", "invoice_date": "Invoice date",
    "purchase_date": "Purchase date", "cost": "Cost (₹)", "funding_source": "Funding source",
    "useful_life_years": "Useful life (years)", "installation_date": "Installation date",
    "warranty_start": "Warranty start", "warranty_end": "Warranty end", "criticality": "Criticality",
    "rfid": "RFID number", "computer_name": "Computer name", "configuration": "Configuration",
    "regulatory_number": "Regulatory / licence number", "department_id": "Department",
    "location_id": "Location", "custodian": "Custodian", "assigned_user": "Assigned user",
    "remarks": "Remarks", "status": "Status",
}
DATE_FIELDS = {"invoice_date", "purchase_date", "installation_date", "warranty_start", "warranty_end"}
DECIMAL_FIELDS = {"cost"}
INT_FIELDS = {"useful_life_years"}
FK_FIELDS = {"category_id": Category, "sub_category_id": Category, "make_id": Make, "model_id": AssetModel,
             "supplier_id": Supplier, "department_id": Department, "location_id": Location}
PLACEMENT_FIELDS = {"department_id", "location_id"}
# Fields changed through the edit form. Placement changes only through a move (recorded action).
ALL_EDIT_FIELDS = [f for f in FIELD_LABELS if f not in PLACEMENT_FIELDS | {"status"}]
CREATE_FIELDS = ALL_EDIT_FIELDS + ["department_id", "location_id"]

TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9/_.\-]{0,59}$")
# FR-25: recovery keys and passwords must never be stored in asset fields.
BITLOCKER_RE = re.compile(r"\b\d{6}(?:-\d{6}){7}\b")
SECRET_WORDS_RE = re.compile(r"(password|passwd|pwd|recovery\s*key|bitlocker)\s*[:=]", re.I)
TAG_PREFIX = "CHRC"


class AssetError(ValueError):
    """A business rule refused the action. ``errors`` maps field -> message."""

    def __init__(self, errors: dict[str, str] | str):
        self.errors = errors if isinstance(errors, dict) else {"__all__": errors}
        super().__init__("; ".join(self.errors.values()))


# ----------------------------------------------------------------------------- parsing

DATE_FORMATS = ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y")


def parse_date(raw) -> date | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"'{s}' is not a date (use DD-MM-YYYY)")


def parse_decimal(raw) -> Decimal | None:
    if raw is None or raw == "":
        return None
    s = str(raw).replace(",", "").replace("₹", "").strip()
    try:
        d = Decimal(s).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        raise ValueError(f"'{raw}' is not an amount") from None
    if d < 0:
        raise ValueError("amount cannot be negative")
    return d


def parse_field(field: str, raw):
    """Convert form/import text into the stored type. Raises ValueError with a message."""
    if isinstance(raw, str):
        raw = " ".join(raw.split()) if field not in ("configuration", "remarks") else raw.strip()
    if raw in (None, ""):
        return None
    if field in DATE_FIELDS:
        return parse_date(raw)
    if field in DECIMAL_FIELDS:
        return parse_decimal(raw)
    if field in INT_FIELDS:
        try:
            v = int(str(raw).strip())
        except ValueError:
            raise ValueError(f"'{raw}' is not a whole number") from None
        if not 0 < v <= 100:
            raise ValueError("must be between 1 and 100")
        return v
    if field in FK_FIELDS:
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise ValueError("choose a value from the list") from None
    if field == "criticality":
        v = str(raw).strip().capitalize()
        if v not in {c.value for c in Criticality}:
            raise ValueError("must be High, Medium or Low")
        return v
    return str(raw)


def contains_secret(value) -> bool:
    return isinstance(value, str) and bool(BITLOCKER_RE.search(value) or SECRET_WORDS_RE.search(value))


# ----------------------------------------------------------------------------- tags

def tag_prefix(category: Category, sub_category: Category | None = None) -> str:
    parts = [TAG_PREFIX, (category.code or "GEN").upper()]
    if sub_category is not None and sub_category.code:
        parts.append(sub_category.code.upper())
    return "/".join(parts)


def next_tag(category: Category, sub_category: Category | None = None) -> str:
    """Allocate the next tag for a prefix, e.g. CHRC/IT/DESKTOP/0322. The sequence row is
    locked so two users saving at once never get the same number."""
    prefix = tag_prefix(category, sub_category)
    seq = db.session.execute(select(TagSequence).where(TagSequence.prefix == prefix).with_for_update()).scalar_one_or_none()
    if seq is None:
        # Start after the highest number already used with this prefix (e.g. imported tags).
        highest = 0
        for (t,) in db.session.execute(select(Asset.tag).where(func.lower(Asset.tag).like(prefix.lower() + "/%"))):
            tail = t[len(prefix) + 1:]
            if tail.isdigit():
                highest = max(highest, int(tail))
        seq = TagSequence(prefix=prefix, last_number=highest)
        db.session.add(seq)
    while True:
        seq.last_number += 1
        tag = f"{prefix}/{seq.last_number:04d}"
        if not tag_exists(tag):
            return tag


def tag_exists(tag: str, exclude_id: int | None = None) -> bool:
    stmt = select(Asset.id).where(func.lower(Asset.tag) == tag.lower())
    if exclude_id:
        stmt = stmt.where(Asset.id != exclude_id)
    return db.session.execute(stmt.limit(1)).first() is not None


def find_by_code(code: str) -> Asset | None:
    """Scan lookup: tag (any case), RFID, or a QR URL containing ?q=<tag>."""
    code = (code or "").strip()
    if "?q=" in code:
        from urllib.parse import unquote
        code = unquote(code.split("?q=", 1)[1].split("&", 1)[0])
    if not code:
        return None
    a = db.session.execute(select(Asset).where(func.lower(Asset.tag) == code.lower())).scalar_one_or_none()
    if a is None:
        a = db.session.execute(select(Asset).where(Asset.rfid == code)).scalars().first()
    return a


def duplicate_serials(serial_no: str | None, make_id, model_id, exclude_id=None) -> list[Asset]:
    """FR-05: same serial for the same make and model -> warning, not a hard stop."""
    if not serial_no:
        return []
    stmt = select(Asset).where(func.lower(Asset.serial_no) == serial_no.lower())
    stmt = stmt.where(Asset.make_id.is_(None) if make_id is None else Asset.make_id == make_id)
    stmt = stmt.where(Asset.model_id.is_(None) if model_id is None else Asset.model_id == model_id)
    if exclude_id:
        stmt = stmt.where(Asset.id != exclude_id)
    return list(db.session.execute(stmt.limit(5)).scalars())


# ----------------------------------------------------------------------------- validation

@dataclass
class Validated:
    values: dict
    warnings: list[str]


def validate(data: dict, *, asset: Asset | None = None, fields: list[str] | set[str]) -> Validated:
    """Parse and check ``data`` for the given fields. ``asset`` is the existing record
    when editing. Returns parsed values or raises AssetError."""
    errors: dict[str, str] = {}
    values: dict = {}
    for f in fields:
        if f not in data:
            continue
        try:
            values[f] = parse_field(f, data.get(f))
        except ValueError as e:
            errors[f] = str(e)
        if contains_secret(values.get(f)):
            errors[f] = "Passwords and recovery keys must not be stored in the asset register."

    def current(f):
        return values[f] if f in values else (getattr(asset, f) if asset is not None else None)

    # Masters must exist and be active.
    for f, model in FK_FIELDS.items():
        v = values.get(f)
        if f in values and v is not None:
            obj = db.session.get(model, v)
            if obj is None or (not obj.active and (asset is None or getattr(asset, f) != v)):
                errors[f] = "choose an active value from the list"

    name = current("name")
    if not name:
        errors.setdefault("name", "required")
    cat_id = current("category_id")
    category = db.session.get(Category, cat_id) if cat_id else None
    if category is None:
        errors.setdefault("category_id", "required")
    elif category.parent_id is not None:
        errors.setdefault("category_id", "choose a main category; put the sub-category in its own field")

    sub_id = current("sub_category_id")
    if sub_id and category is not None:
        sub = db.session.get(Category, sub_id)
        if sub is None or sub.parent_id != category.id:
            errors.setdefault("sub_category_id", f"is not a sub-category of {category.name}")

    model_id, make_id = current("model_id"), current("make_id")
    if model_id:
        m = db.session.get(AssetModel, model_id)
        if m is not None:
            if make_id and m.make_id != make_id:
                errors.setdefault("model_id", "does not belong to the chosen make")
            elif not make_id:
                values["make_id"] = make_id = m.make_id

    tag = current("tag")
    if tag:
        if not TAG_RE.match(tag):
            errors.setdefault("tag", "use English letters, numbers and / - _ . only (max 60)")
        elif tag_exists(tag, asset.id if asset else None):
            errors.setdefault("tag", "is already used by another asset (tags are never reused)")
    elif asset is not None:
        errors.setdefault("tag", "required")

    ws, we = current("warranty_start"), current("warranty_end")
    if ws and we and we < ws:
        errors.setdefault("warranty_end", "is before warranty start")

    # Category-specific required fields (FR-05 AC).
    if category is not None:
        for f in category.required_fields or []:
            if f in FIELD_LABELS and not current(f):
                errors.setdefault(f, f"required for {category.name}")

    if errors:
        raise AssetError(errors)

    warnings = []
    dups = duplicate_serials(current("serial_no"), make_id, model_id, asset.id if asset else None)
    if dups:
        warnings.append("Serial number " + str(current("serial_no")) + " is already recorded for "
                        + ", ".join(d.tag for d in dups) + " with the same make and model.")
    return Validated(values, warnings)


# ----------------------------------------------------------------------------- status model

def placement_status(location: Location | None, department_id: int | None) -> AssetStatus:
    """G9: store locations (or nowhere yet) mean In store; anywhere else means In use."""
    if location is not None:
        return AssetStatus.IN_STORE if location.is_store else AssetStatus.IN_USE
    return AssetStatus.IN_STORE if department_id is None else AssetStatus.IN_USE


def _event(asset: Asset, etype: EventType, **kw) -> AssetEvent:
    uid, _, ip = audit.actor()
    ev = AssetEvent(asset=asset, event_type=etype.value, user_id=uid, ip=ip, at=utcnow(), **kw)
    db.session.add(ev)
    return ev


def _set_status(asset: Asset, new: AssetStatus):
    if asset.status != new.value:
        asset.status = new.value
        asset.status_changed_at = utcnow()


def create(data: dict, *, user_id: int | None, fields=None, event_type=EventType.CREATED,
           import_batch_id: int | None = None, note: str | None = None, confirm_warnings=True,
           initial_status: AssetStatus | None = None, extra: dict | None = None) -> tuple[Asset, list[str]]:
    """Register an asset. ``initial_status`` overrides the placement rule (GRN receipts start in
    CWIP); ``extra`` sets columns that are not form fields (e.g. grn_line_id)."""
    v = validate(data, fields=fields or CREATE_FIELDS)
    vals = v.values
    category = db.session.get(Category, vals["category_id"])
    if not vals.get("tag"):
        sub = db.session.get(Category, vals["sub_category_id"]) if vals.get("sub_category_id") else None
        vals["tag"] = next_tag(category, sub)
    if vals.get("location_id") and not vals.get("department_id"):
        loc = db.session.get(Location, vals["location_id"])
        vals["department_id"] = loc.department_id
    if not vals.get("criticality") and category.default_criticality:
        vals["criticality"] = category.default_criticality
    if not vals.get("useful_life_years"):
        model = db.session.get(AssetModel, vals["model_id"]) if vals.get("model_id") else None
        vals["useful_life_years"] = (model and model.useful_life_years) or category.useful_life_years
    if v.warnings and not confirm_warnings:
        raise AssetError({"__warning__": " ".join(v.warnings)})
    asset = Asset(**{k: val for k, val in vals.items() if k in FIELD_LABELS},
                  created_by_id=user_id, import_batch_id=import_batch_id, **(extra or {}))
    location = db.session.get(Location, asset.location_id) if asset.location_id else None
    asset.status = (initial_status or placement_status(location, asset.department_id)).value
    asset.status_changed_at = utcnow()
    db.session.add(asset)
    _event(asset, event_type, to_status=asset.status, to_department_id=asset.department_id,
           to_location_id=asset.location_id, note=note)
    return asset, v.warnings


def update(asset: Asset, data: dict, *, allowed: set[str], confirm_warnings=True) -> tuple[dict, list[str]]:
    """Edit register fields. Fields outside ``allowed`` are ignored, never trusted."""
    if asset.status == AssetStatus.DISPOSED.value:
        raise AssetError("Disposed assets are read-only.")
    fields = [f for f in ALL_EDIT_FIELDS if f in allowed and f in data]
    v = validate(data, asset=asset, fields=fields)
    if v.warnings and not confirm_warnings:
        raise AssetError({"__warning__": " ".join(v.warnings)})
    changed = {}
    for f, val in v.values.items():
        if getattr(asset, f) != val:
            changed[f] = (getattr(asset, f), val)
            setattr(asset, f, val)
    return changed, v.warnings


BLOCKED_FOR_MOVE = {AssetStatus.DISPOSED, AssetStatus.MISSING}


def move(asset: Asset, *, department_id: int | None, location_id: int | None, person: str | None = None,
         note: str | None = None) -> AssetEvent:
    """Allocate, transfer or return to store (Phase 1: direct move by the store team)."""
    st = asset.status_enum
    if st in BLOCKED_FOR_MOVE:
        raise AssetError(f"A {st.label.lower()} asset cannot be moved." +
                         (" Mark it found first." if st == AssetStatus.MISSING else ""))
    location = db.session.get(Location, location_id) if location_id else None
    if location_id and (location is None or not location.active):
        raise AssetError({"location_id": "choose an active location"})
    if department_id:
        dept = db.session.get(Department, department_id)
        if dept is None or not dept.active:
            raise AssetError({"department_id": "choose an active department"})
    elif location is not None:
        department_id = location.department_id
    if location is not None and location.department_id and department_id and location.department_id != department_id:
        raise AssetError({"location_id": "belongs to a different department"})
    if department_id == asset.department_id and location_id == asset.location_id:
        raise AssetError("The asset is already there.")
    if contains_secret(note) or contains_secret(person):
        raise AssetError("Passwords and recovery keys must not be recorded.")
    old_status = asset.status
    ev = _event(asset, EventType.MOVED, from_status=old_status, from_department_id=asset.department_id,
                from_location_id=asset.location_id, to_department_id=department_id, to_location_id=location_id,
                person=person, note=note)
    asset.department_id, asset.location_id = department_id, location_id
    if st in (AssetStatus.IN_STORE, AssetStatus.IN_USE):
        _set_status(asset, placement_status(location, department_id))
    ev.to_status = asset.status
    return ev


@dataclass(frozen=True)
class StatusAction:
    key: str
    label: str
    allowed_from: frozenset
    to: AssetStatus | None  # None = back to In store / In use from placement
    permission: str
    danger: bool = False


def _fs(*s):
    return frozenset(s)


S = AssetStatus
STATUS_ACTIONS: dict[str, StatusAction] = {a.key: a for a in [
    StatusAction("send_maintenance", "Send for maintenance", _fs(S.IN_STORE, S.IN_USE, S.IDLE), S.UNDER_MAINTENANCE, "asset.status"),
    StatusAction("return_maintenance", "Back from maintenance", _fs(S.UNDER_MAINTENANCE), None, "asset.status"),
    StatusAction("out_of_service", "Mark out of service (unsafe)", _fs(S.IN_STORE, S.IN_USE, S.UNDER_MAINTENANCE, S.IDLE),
                 S.OUT_OF_SERVICE, "asset.status", danger=True),
    StatusAction("return_to_service", "Return to service (checked safe)", _fs(S.OUT_OF_SERVICE), None, "asset.status"),
    StatusAction("mark_missing", "Mark missing", _fs(S.IN_STORE, S.IN_USE, S.UNDER_MAINTENANCE, S.OUT_OF_SERVICE,
                                                     S.ON_HOLD, S.IDLE), S.MISSING, "asset.move", danger=True),
    # EAMS FRS: QA hold / release tags (FR-5.1)
    StatusAction("qa_hold", "Place QA hold (quarantine)", _fs(S.IN_STORE, S.IN_USE, S.UNDER_MAINTENANCE, S.OUT_OF_SERVICE,
                                                             S.IDLE),
                 S.ON_HOLD, "qa.hold", danger=True),
    StatusAction("qa_release", "Release QA hold", _fs(S.ON_HOLD), None, "qa.hold"),
    StatusAction("mark_idle", "Put on standby (idle)", _fs(S.IN_STORE, S.IN_USE), S.IDLE, "asset.status"),
    StatusAction("end_idle", "Bring back from standby", _fs(S.IDLE), None, "asset.status"),
    StatusAction("mark_found", "Mark found", _fs(S.MISSING), None, "asset.move"),
]}


def available_actions(asset: Asset, can) -> list[StatusAction]:
    return [a for a in STATUS_ACTIONS.values() if asset.status_enum in a.allowed_from and can(a.permission)]


def change_status(asset: Asset, action_key: str, *, note: str) -> AssetEvent:
    action = STATUS_ACTIONS.get(action_key)
    if action is None:
        raise AssetError("Unknown action.")
    if asset.status_enum not in action.allowed_from:
        raise AssetError(f"'{action.label}' is not possible while the asset is {asset.status_label.lower()}.")
    if not note or len(note.strip()) < 3:
        raise AssetError({"note": "Give a reason (at least 3 characters)."})
    if contains_secret(note):
        raise AssetError("Passwords and recovery keys must not be recorded.")
    old = asset.status
    new = action.to or placement_status(asset.location, asset.department_id)
    if new in (S.IN_STORE, S.IN_USE):
        from .calibration import blocked_reason
        if why := blocked_reason(asset):
            raise AssetError(why)
    _set_status(asset, new)
    return _event(asset, EventType.STATUS, from_status=old, to_status=new.value, note=note.strip(),
                  from_department_id=asset.department_id, to_department_id=asset.department_id,
                  from_location_id=asset.location_id, to_location_id=asset.location_id)


def record_sighting(asset: Asset, *, where: str, condition: str | None, user_id: int | None) -> AssetEvent:
    """Floor staff 'I saw it here' update from a scan (FR-18 groundwork)."""
    where = " ".join((where or "").split())
    if len(where) < 2:
        raise AssetError({"where": "Say where the asset is (ward / room / bed)."})
    if contains_secret(where):
        raise AssetError("Passwords and recovery keys must not be recorded.")
    asset.last_seen_at = utcnow()
    asset.last_seen_location = where[:200]
    asset.last_seen_by_id = user_id
    return _event(asset, EventType.LOCATION_SEEN, note=f"{where}" + (f" — condition: {condition}" if condition else ""))


def correct_move(event: AssetEvent, *, note: str) -> AssetEvent:
    """Reverse a wrong move with a new correcting entry; nothing is deleted (FR-09)."""
    if event.event_type != EventType.MOVED.value:
        raise AssetError("Only moves can be corrected.")
    if event.corrected_by_event_id:
        raise AssetError("This move has already been corrected.")
    asset = event.asset
    latest = asset.events.filter(AssetEvent.event_type.in_([EventType.MOVED.value, EventType.CORRECTION.value])).first()
    if latest is None or latest.id != event.id:
        raise AssetError("Only the most recent move can be corrected; correct later moves first.")
    if asset.status_enum in BLOCKED_FOR_MOVE:
        raise AssetError(f"A {asset.status_label.lower()} asset cannot be moved.")
    if not note or len(note.strip()) < 3:
        raise AssetError({"note": "Give a reason for the correction."})
    location = db.session.get(Location, event.from_location_id) if event.from_location_id else None
    old_status = asset.status
    fix = _event(asset, EventType.CORRECTION, from_status=old_status, from_department_id=asset.department_id,
                 from_location_id=asset.location_id, to_department_id=event.from_department_id,
                 to_location_id=event.from_location_id, corrects_event_id=event.id, note=note.strip())
    asset.department_id, asset.location_id = event.from_department_id, event.from_location_id
    if asset.status_enum in (AssetStatus.IN_STORE, AssetStatus.IN_USE):
        _set_status(asset, placement_status(location, asset.department_id))
    fix.to_status = asset.status
    db.session.flush()
    event.corrected_by_event_id = fix.id
    return fix
