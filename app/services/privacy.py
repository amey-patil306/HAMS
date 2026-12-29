"""FR-25: find and erase a person's data across every personal field.

The registry below is the single list of fields that hold personal data; the legal team
approves it (docs/PRIVACY.md). Audit entries are legally required records: they are kept,
and only Admin and Auditor can read them."""
from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import func, or_, select

from ..extensions import db
from ..models import Asset, AssetEvent, Department, Supplier, User

ERASED = "[erased]"

# (model, field, how) - how: "exact" replaces a whole-field match, "text" replaces the name inside free text
PERSONAL_FIELDS = [
    (Asset, "custodian", "exact"),
    (Asset, "assigned_user", "exact"),
    (Asset, "remarks", "text"),
    (Asset, "configuration", "text"),
    (AssetEvent, "person", "exact"),
    (AssetEvent, "note", "text"),
    (Department, "incharge_name", "exact"),
    (Supplier, "contact_person", "exact"),
]
USER_FIELDS = ("full_name", "email", "phone")


@dataclass
class Hit:
    table: str
    record_id: int
    label: str
    field: str
    value: str


def _label(obj) -> str:
    if isinstance(obj, Asset):
        return f"Asset {obj.tag}"
    if isinstance(obj, AssetEvent):
        return f"History entry #{obj.id} of asset {obj.asset.tag if obj.asset else obj.asset_id}"
    return f"{obj.__tablename__.capitalize()} {getattr(obj, 'name', obj.id)}"


def find(name: str) -> list[Hit]:
    name = " ".join((name or "").split())
    if len(name) < 3:
        return []
    low = name.lower()
    hits: list[Hit] = []
    for model, field, how in PERSONAL_FIELDS:
        col = getattr(model, field)
        cond = func.lower(func.trim(col)) == low if how == "exact" else func.lower(col).contains(low, autoescape=True)
        for obj in db.session.execute(select(model).where(cond)).scalars():
            hits.append(Hit(model.__tablename__, obj.id, _label(obj), field, getattr(obj, field)))
    conds = [func.lower(func.trim(getattr(User, f))) == low for f in USER_FIELDS]
    for u in db.session.execute(select(User).where(or_(*conds))).scalars():
        for f in USER_FIELDS:
            v = getattr(u, f)
            if v and v.strip().lower() == low:
                hits.append(Hit("app_user", u.id, f"User account {u.username}", f, v))
    return hits


def erase(name: str) -> tuple[int, list[str]]:
    """Replace the name everywhere it appears in personal fields. Active user accounts are
    not erased (they must be disabled first). Returns (records changed, notes)."""
    name = " ".join((name or "").split())
    notes: list[str] = []
    if len(name) < 3:
        return 0, ["Enter at least 3 characters."]
    pattern = re.compile(re.escape(name), re.I)
    changed = 0
    for hit in find(name):
        if hit.table == "app_user":
            u = db.session.get(User, hit.record_id)
            if u.active:
                notes.append(f"User account {u.username} is active: disable it first, then erase.")
                continue
            if hit.field == "full_name":
                u.full_name = ERASED
            else:
                setattr(u, hit.field, None)
            changed += 1
            continue
        model = next(m for m, f, _ in PERSONAL_FIELDS if m.__tablename__ == hit.table and f == hit.field)
        how = next(h for m, f, h in PERSONAL_FIELDS if m is model and f == hit.field)
        obj = db.session.get(model, hit.record_id)
        old = getattr(obj, hit.field) or ""
        setattr(obj, hit.field, ERASED if how == "exact" else pattern.sub(ERASED, old))
        changed += 1
    return changed, notes
