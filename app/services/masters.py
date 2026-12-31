"""Master list definitions and duplicate merging (FR-04)."""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import delete, func, insert, select, update

from ..extensions import db
from ..models import (FAILURE_CODE_KINDS, Asset, AssetClass, AssetEvent, AssetModel, Category, Criticality, Department,
                      FailureCode, ImportAlias, Location, Make, Supplier, Ticket, user_departments)
from . import audit


@dataclass
class FieldSpec:
    name: str
    label: str
    kind: str = "text"   # text, bool, int, select, fk, json_list, skills, email
    required: bool = False
    options: list | None = None   # for select: [(value, label)]
    fk: str | None = None         # master kind for fk
    help: str | None = None


@dataclass
class MasterSpec:
    kind: str
    model: type
    title: str
    singular: str
    fields: list[FieldSpec]
    list_columns: list[tuple[str, str]]          # (attribute/property, header)
    search: list[str] = field(default_factory=lambda: ["name"])
    # (model, column) pairs that point at this master; used by merge
    references: list[tuple[type, str]] = field(default_factory=list)


def _norm(v: str | None) -> str:
    return " ".join((v or "").split()).upper()


CRITICALITY_OPTIONS = [(c.value, c.value) for c in Criticality]
ASSET_CLASS_OPTIONS = [(c.value, c.label) for c in AssetClass]

SPECS: dict[str, MasterSpec] = {s.kind: s for s in [
    MasterSpec("department", Department, "Departments", "department",
               [FieldSpec("name", "Department name", required=True), FieldSpec("code", "Short code"),
                FieldSpec("incharge_name", "In-charge"), FieldSpec("phone", "Phone / extension")],
               [("name", "Department"), ("code", "Code"), ("incharge_name", "In-charge")],
               search=["name", "code"],
               references=[(Asset, "department_id"), (Location, "department_id"),
                           (AssetEvent, "from_department_id"), (AssetEvent, "to_department_id")]),
    MasterSpec("location", Location, "Locations", "location",
               [FieldSpec("building", "Building", required=True), FieldSpec("floor", "Floor"),
                FieldSpec("ward", "Ward / area"), FieldSpec("room", "Room"),
                FieldSpec("department_id", "Department", "fk", fk="department"),
                FieldSpec("is_store", "This is a store (assets here count as In store)", "bool")],
               [("name", "Location"), ("department", "Department"), ("is_store", "Store")],
               search=["name"],
               references=[(Asset, "location_id"), (AssetEvent, "from_location_id"), (AssetEvent, "to_location_id")]),
    MasterSpec("category", Category, "Categories", "category",
               [FieldSpec("name", "Name", required=True),
                FieldSpec("parent_id", "Parent category (blank = main category)", "fk", fk="category"),
                FieldSpec("code", "Tag code", help="Used in automatic tags, e.g. CHRC/<code>/0001"),
                FieldSpec("asset_class", "Looked after by", "select", required=True, options=ASSET_CLASS_OPTIONS),
                FieldSpec("useful_life_years", "Useful life (years)", "int"),
                FieldSpec("depreciation_method", "Depreciation method", "select",
                          options=[("SLM", "Straight line (SLM)"), ("WDV", "Written-down value (WDV)"),
                                   ("UOP", "Units of production (UOP)")], help="Blank = straight line"),
                FieldSpec("residual_percent", "Residual value (% of cost)", "int", help="Blank = 5%"),
                FieldSpec("uop_meter", "UOP meter", "select",
                          options=[("hours", "Operating hours"), ("cycles", "Cycles / shots"), ("km", "Kilometres")],
                          help="For units of production: the meter that measures use"),
                FieldSpec("uop_total_units", "UOP lifetime units", "int",
                          help="Units expected over the asset's life, e.g. 40000 hours"),
                FieldSpec("default_criticality", "Default criticality", "select", options=CRITICALITY_OPTIONS),
                FieldSpec("required_fields", "Required asset fields", "json_list",
                          help="Asset fields that must be filled for this category"),
                FieldSpec("safety_critical", "Safety-critical (QA hold when calibration is overdue)", "bool"),
                FieldSpec("required_skills", "Skills an engineer needs to work on it", "skills",
                          help="Work orders on this category are assigned only to engineers holding every skill ticked")],
               [("full_name", "Category"), ("code", "Code"), ("asset_class", "Team"), ("useful_life_years", "Life (yrs)")],
               search=["name", "code"],
               references=[(Asset, "category_id"), (Asset, "sub_category_id"), (Category, "parent_id"),
                           (AssetModel, "category_id")]),
    MasterSpec("make", Make, "Makes", "make", [FieldSpec("name", "Make / manufacturer", required=True)],
               [("name", "Make")], references=[(Asset, "make_id"), (AssetModel, "make_id")]),
    MasterSpec("model", AssetModel, "Models", "model",
               [FieldSpec("make_id", "Make", "fk", required=True, fk="make"),
                FieldSpec("name", "Model", required=True),
                FieldSpec("category_id", "Category", "fk", fk="category"),
                FieldSpec("default_criticality", "Default criticality", "select", options=CRITICALITY_OPTIONS),
                FieldSpec("useful_life_years", "Useful life (years)", "int")],
               [("full_name", "Model"), ("category", "Category"), ("default_criticality", "Criticality")],
               references=[(Asset, "model_id")]),
    MasterSpec("supplier", Supplier, "Suppliers", "supplier",
               [FieldSpec("name", "Supplier name", required=True), FieldSpec("contact_person", "Contact person"),
                FieldSpec("phone", "Phone"), FieldSpec("email", "Email", "email"),
                FieldSpec("gstin", "GSTIN"), FieldSpec("address", "Address")],
               [("name", "Supplier"), ("contact_person", "Contact"), ("phone", "Phone")],
               search=["name", "contact_person"], references=[(Asset, "supplier_id")]),
    MasterSpec("failure_code", FailureCode, "Failure codes", "failure code",
               [FieldSpec("kind", "Type", "select", required=True, options=list(FAILURE_CODE_KINDS.items())),
                FieldSpec("code", "Code", required=True, help="Short code, e.g. PWR-01"),
                FieldSpec("name", "Description", required=True),
                FieldSpec("asset_class", "Only for", "select", options=ASSET_CLASS_OPTIONS,
                          help="Leave blank to use for any equipment")],
               [("code", "Code"), ("name", "Description"), ("kind", "Type"), ("asset_class", "Only for")],
               search=["code", "name"],
               references=[(Ticket, "symptom_id"), (Ticket, "failure_mode_id"), (Ticket, "cause_id"),
                           (Ticket, "remedy_id")]),
]}


def options(kind: str, include_inactive_id: int | None = None) -> list[tuple[int, str]]:
    """(id, label) pairs for a select box."""
    spec = SPECS[kind]
    m = spec.model
    stmt = select(m).where((m.active.is_(True)) | (m.id == (include_inactive_id or -1)))
    if kind == "category":
        rows = db.session.execute(stmt).scalars().all()
        return sorted(((c.id, c.full_name) for c in rows), key=lambda x: x[1].lower())
    rows = db.session.execute(stmt.order_by(func.lower(m.name))).scalars().all()
    label = (lambda o: o.full_name) if kind == "model" else (lambda o: o.name)
    return [(o.id, label(o)) for o in rows]


class MergeError(ValueError):
    pass


def merge(kind: str, source_id: int, target_id: int) -> dict:
    """Move every record that points at ``source`` to ``target``; keep source inactive
    and remember its spelling as an import alias. Returns counts per reference."""
    spec = SPECS[kind]
    m = spec.model
    if source_id == target_id:
        raise MergeError("Choose two different entries.")
    source, target = db.session.get(m, source_id), db.session.get(m, target_id)
    if source is None or target is None:
        raise MergeError("Entry not found.")
    if not target.active:
        raise MergeError("The entry to keep must be active.")
    if source.merged_into_id:
        raise MergeError("That entry was already merged.")
    if kind == "category" and (source.parent_id is None) != (target.parent_id is None):
        raise MergeError("A main category can only be merged with a main category, and a sub-category with a sub-category.")
    counts: dict[str, int] = {}

    if kind == "make":
        # Models of the source make that clash by name with the target's are merged first.
        for model in db.session.execute(select(AssetModel).where(AssetModel.make_id == source.id)).scalars().all():
            clash = db.session.execute(select(AssetModel).where(
                AssetModel.make_id == target.id, func.lower(AssetModel.name) == model.name.lower())).scalar_one_or_none()
            if clash is not None:
                merge("model", model.id, clash.id)

    for ref_model, col in spec.references:
        column = getattr(ref_model, col)
        if ref_model is Asset:
            # Through the ORM so each asset's change appears in its own audit history.
            assets = db.session.execute(select(Asset).where(column == source.id)).scalars().all()
            for a in assets:
                setattr(a, col, target.id)
            n = len(assets)
        else:
            n = db.session.execute(update(ref_model).where(column == source.id).values({col: target.id})).rowcount
        counts[f"{ref_model.__tablename__}.{col}"] = n

    if kind == "department":
        users = db.session.execute(select(user_departments.c.user_id).where(
            user_departments.c.department_id == source.id)).scalars().all()
        for uid in users:
            exists = db.session.execute(select(user_departments).where(
                user_departments.c.user_id == uid, user_departments.c.department_id == target.id)).first()
            if not exists:
                db.session.execute(insert(user_departments).values(user_id=uid, department_id=target.id))
        db.session.execute(delete(user_departments).where(user_departments.c.department_id == source.id))
        counts["user_department"] = len(users)

    # Re-point aliases and add the merged spelling as a new alias.
    db.session.execute(update(ImportAlias).where(ImportAlias.kind == kind, ImportAlias.target_id == source.id)
                       .values(target_id=target.id))
    raw = _norm(source.name)
    if not db.session.execute(select(ImportAlias).where(ImportAlias.kind == kind, ImportAlias.raw_value == raw)).first():
        db.session.add(ImportAlias(kind=kind, raw_value=raw, target_id=target.id))

    source.active = False
    source.merged_into_id = target.id
    db.session.flush()
    for a in db.session.identity_map.values():
        if isinstance(a, Asset):
            db.session.expire(a, ["department", "location", "category", "sub_category", "make", "model", "supplier"])
    audit.log("master.merge", entity=target, summary=f"Merged {kind} '{source.name}' (#{source.id}) into '{target.name}' (#{target.id})",
              context={"source_id": source.id, "counts": counts})
    return counts
