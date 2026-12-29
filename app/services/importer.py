"""FR-23 asset import: upload -> preview (add / change / unchanged / reject) -> map unknown
master spellings -> confirm. Nothing touches the register until confirm, and the
whole confirm runs in one transaction tagged with the batch number."""
from __future__ import annotations

import csv
import hashlib
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetModel, AssetStatus, Category, Department, EventType, ImportAction, ImportAlias,
                      ImportBatch, ImportRow, ImportStatus, Location, Make, Supplier)
from ..models.mixins import utcnow
from . import assets as asset_svc
from . import audit

# canonical column -> accepted header spellings (lower case, spaces/underscores ignored)
COLUMNS: dict[str, list[str]] = {
    "tag": ["tag", "assettag", "code", "assetcode", "assetno", "assetnumber"],
    "name": ["name", "assetname", "description"],
    "category": ["category"],
    "sub_category": ["subcategory", "type"],
    "make": ["make", "manufacturer", "brand"],
    "model": ["model"],
    "serial_no": ["serialno", "serial", "serialnumber", "slno"],
    "supplier": ["supplier", "vendor"],
    "po_number": ["ponumber", "po", "purchaseorder"],
    "invoice_number": ["invoicenumber", "invoiceno", "invoice"],
    "invoice_date": ["invoicedate"],
    "purchase_date": ["purchasedate"],
    "cost": ["cost", "value", "amount", "price"],
    "funding_source": ["fundingsource", "funding"],
    "useful_life_years": ["usefullifeyears", "usefullife", "life"],
    "installation_date": ["installationdate", "installdate"],
    "warranty_start": ["warrantystart"],
    "warranty_end": ["warrantyend", "warrantytill", "warranty"],
    "criticality": ["criticality"],
    "rfid": ["rfid", "rfidno", "rfidnumber"],
    "computer_name": ["computername", "hostname", "pcname"],
    "configuration": ["configuration", "config"],
    "regulatory_number": ["regulatorynumber", "licencenumber", "licensenumber"],
    "department": ["department", "dept"],
    "location": ["location"],
    "custodian": ["custodian"],
    "assigned_user": ["assigneduser", "user", "username"],
    "remarks": ["remarks", "notes"],
    "details": ["details"],  # legacy prototype column: "PC: <name>" or free text
}
MASTER_COLUMNS = {"category": "category_id", "sub_category": "sub_category_id", "make": "make_id",
                  "model": "model_id", "supplier": "supplier_id", "department": "department_id",
                  "location": "location_id"}
MASTER_MODELS = {"category": Category, "sub_category": Category, "make": Make, "model": AssetModel,
                 "supplier": Supplier, "department": Department, "location": Location}
TEMPLATE_COLUMNS = [c for c in COLUMNS if c != "details"]
SENSITIVE_HEADER = re.compile(r"password|passwd|bitlocker|recovery|secret|pin\b", re.I)
MAX_ROWS = 20000


class ImportFileError(ValueError):
    pass


def _key(h: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (h or "").lower())


HEADER_LOOKUP = {alias: canon for canon, aliases in COLUMNS.items() for alias in aliases}


def norm(v) -> str:
    return " ".join(str(v or "").split()).upper()


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.date().strftime("%d-%m-%Y")
    if isinstance(v, date):
        return v.strftime("%d-%m-%Y")
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def read_file(filename: str, data: bytes) -> tuple[list[str], list[dict]]:
    """Return (original headers, rows as {canonical: text}). Raises ImportFileError."""
    name = filename.lower()
    if name.endswith(".xlsx"):
        try:
            wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception:
            raise ImportFileError("The Excel file could not be read.") from None
        ws = wb["Assets"] if "Assets" in wb.sheetnames else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        headers = [_cell(h) for h in next(it, [])]
        raw_rows = [[_cell(v) for v in r] for r in it]
    elif name.endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
        reader = csv.reader(io.StringIO(text))
        headers = [h.strip() for h in next(reader, [])]
        raw_rows = [[v.strip() for v in r] for r in reader]
    else:
        raise ImportFileError("Upload a .xlsx or .csv file.")

    bad = [h for h in headers if h and SENSITIVE_HEADER.search(h)]
    if bad:
        raise ImportFileError("The file has columns that look like passwords or recovery keys ("
                              + ", ".join(bad) + "). Remove them; they must never be imported (FR-25).")
    canon = []
    for h in headers:
        c = HEADER_LOOKUP.get(_key(h))
        if c in canon:
            raise ImportFileError(f"Two columns mean '{c}'. Keep only one.")
        canon.append(c)
    if "tag" not in canon and "name" not in canon:
        raise ImportFileError("The first row must hold column names. Download the template to see them.")
    rows = []
    for r in raw_rows:
        if not any(r):
            continue
        rows.append({c: (r[i] if i < len(r) else "") for i, c in enumerate(canon) if c})
        if len(rows) > MAX_ROWS:
            raise ImportFileError(f"At most {MAX_ROWS} rows per import.")
    if not rows:
        raise ImportFileError("The file has no data rows.")
    return headers, rows


def stage(filename: str, data: bytes, *, user_id: int, overwrite_blanks: bool) -> ImportBatch:
    headers, rows = read_file(filename, data)
    batch = ImportBatch(filename=filename[:255], file_sha256=hashlib.sha256(data).hexdigest(),
                        uploaded_by_id=user_id, overwrite_blanks=overwrite_blanks, headers=headers)
    db.session.add(batch)
    db.session.flush()
    db.session.add_all(ImportRow(batch_id=batch.id, line_no=i, raw=r) for i, r in enumerate(rows, start=2))
    db.session.flush()
    audit.log("import.upload", entity=batch, summary=f"{filename}: {len(rows)} rows",
              context={"sha256": batch.file_sha256})
    analyse(batch)
    return batch


# ----------------------------------------------------------------------------- master resolution

@dataclass
class Unknown:
    kind: str           # alias kind, e.g. department, model:12, sub_category:3
    column: str         # import column
    value: str          # as typed (first spelling seen)
    lines: list[int] = field(default_factory=list)

    @property
    def raw(self) -> str:
        return norm(self.value)

    @property
    def master_kind(self) -> str:
        return {"sub_category": "category"}.get(self.column, self.column)


class Resolver:
    """Finds master ids by exact name (ignoring case/spaces) or by a saved alias."""

    def __init__(self):
        self.cache: dict[tuple[str, str], int | None] = {}
        self.unknown: dict[tuple[str, str], Unknown] = {}

    def resolve(self, column: str, value: str, line: int, parent_id: int | None = None) -> int | None:
        if not value:
            return None
        kind = column if column not in ("model", "sub_category") else f"{column}:{parent_id or 0}"
        raw = norm(value)
        ck = (kind, raw)
        if ck not in self.cache:
            self.cache[ck] = self._lookup(column, kind, raw, parent_id)
        rid = self.cache[ck]
        if rid is None:
            u = self.unknown.setdefault(ck, Unknown(kind, column, " ".join(value.split())))
            u.lines.append(line)
        return rid

    def _lookup(self, column, kind, raw, parent_id):
        model = MASTER_MODELS[column]
        stmt = select(model).where(func.upper(model.name) == raw)
        if column == "model":
            if not parent_id:
                return None
            stmt = stmt.where(AssetModel.make_id == parent_id)
        elif column == "sub_category":
            if not parent_id:
                return None
            stmt = stmt.where(Category.parent_id == parent_id)
        elif column == "category":
            stmt = stmt.where(Category.parent_id.is_(None))
        obj = db.session.execute(stmt).scalars().first()
        if obj is None:
            alias = db.session.execute(select(ImportAlias).where(ImportAlias.kind == kind,
                                                                 ImportAlias.raw_value == raw)).scalar_one_or_none()
            obj = db.session.get(model, alias.target_id) if alias else None
        while obj is not None and obj.merged_into_id:  # follow merges to the survivor
            obj = db.session.get(model, obj.merged_into_id)
        return obj.id if obj is not None and obj.active else None


# ----------------------------------------------------------------------------- analysis

@dataclass
class Analysis:
    rows: list[ImportRow]
    unknown: list[Unknown]
    counts: dict[str, int]


def _row_data(raw: dict, resolver: Resolver, line: int) -> tuple[dict, list[str]]:
    """Turn a raw row into asset field values (strings / ids). Returns (data, errors)."""
    data: dict = {}
    errors: list[str] = []
    for col, val in raw.items():
        if col in MASTER_COLUMNS or col == "details":
            continue
        data[col] = val
    details = raw.get("details", "")
    if details:
        if details.upper().startswith("PC:") and not raw.get("computer_name"):
            data["computer_name"] = details[3:].strip()
        elif not raw.get("remarks"):
            data["remarks"] = details
    cat_id = resolver.resolve("category", raw.get("category", ""), line)
    make_id = resolver.resolve("make", raw.get("make", ""), line)
    ids = {
        "category_id": cat_id,
        "sub_category_id": resolver.resolve("sub_category", raw.get("sub_category", ""), line, cat_id) if cat_id else None,
        "make_id": make_id,
        "model_id": resolver.resolve("model", raw.get("model", ""), line, make_id) if make_id else None,
        "supplier_id": resolver.resolve("supplier", raw.get("supplier", ""), line),
        "department_id": resolver.resolve("department", raw.get("department", ""), line),
        "location_id": resolver.resolve("location", raw.get("location", ""), line),
    }
    for col, f in MASTER_COLUMNS.items():
        if col not in raw:
            continue
        val = raw.get(col, "")
        if val and ids[f] is None:
            if col == "model" and not make_id:
                errors.append("Model given without a known make")
            elif col == "sub_category" and not cat_id:
                errors.append("Sub-category given without a known category")
            else:
                errors.append(f"Unknown {col.replace('_', '-')} '{val}' - map it below")
        data[f] = ids[f] if val else ""
    return data, errors


def analyse(batch: ImportBatch) -> Analysis:
    rows: list[ImportRow] = batch.rows.all()
    resolver = Resolver()
    tags = {r.raw.get("tag", "").strip().lower() for r in rows if r.raw.get("tag")}
    existing: dict[str, Asset] = {}
    tag_list = list(tags)
    for i in range(0, len(tag_list), 500):
        chunk = tag_list[i:i + 500]
        for a in db.session.execute(select(Asset).where(func.lower(Asset.tag).in_(chunk))).scalars():
            existing[a.tag.lower()] = a
    seen_tags: dict[str, int] = {}
    seen_serials: dict[tuple, int] = {}
    counts = {a.value: 0 for a in ImportAction}

    for row in rows:
        raw = row.raw
        data, errors = _row_data(raw, resolver, row.line_no)
        warnings: list[str] = []
        changes: dict = {}
        tag = (raw.get("tag") or "").strip()
        asset = existing.get(tag.lower()) if tag else None
        if tag:
            if tag.lower() in seen_tags:
                errors.append(f"Tag repeated in this file (first on line {seen_tags[tag.lower()]})")
            seen_tags.setdefault(tag.lower(), row.line_no)
        for col, val in raw.items():
            if asset_svc.contains_secret(val):
                errors.append(f"Column '{col}' looks like a password or recovery key; remove it")

        if not errors:
            try:
                if asset is None:
                    present = [f for f, v in data.items() if v not in ("", None)]
                    v = asset_svc.validate(data, fields=present)
                    if v.values.get("department_id") is None and v.values.get("location_id") is None:
                        warnings.append("No department or location: the asset will be In store")
                    warnings += v.warnings
                    changes = {f: [None, audit._jsonable(val)] for f, val in v.values.items() if val is not None}
                else:
                    if asset.status == AssetStatus.DISPOSED.value:
                        raise asset_svc.AssetError("Asset is disposed; it cannot be changed")
                    present = [f for f, val in data.items()
                               if f in asset_svc.FIELD_LABELS and (val not in ("", None) or batch.overwrite_blanks)]
                    present = [f for f in present if not (f == "tag")]
                    v = asset_svc.validate(data, asset=asset, fields=present)
                    warnings += v.warnings
                    for f, val in v.values.items():
                        if f in ("category_id", "name") and val is None:
                            continue  # required fields are never blanked
                        if getattr(asset, f) != val:
                            changes[f] = [audit._jsonable(getattr(asset, f)), audit._jsonable(val)]
                    if ("department_id" in changes or "location_id" in changes) and \
                            asset.status_enum in asset_svc.BLOCKED_FOR_MOVE:
                        raise asset_svc.AssetError(f"Asset is {asset.status_label.lower()}; it cannot be moved by import")
            except asset_svc.AssetError as e:
                errors += [f"{asset_svc.FIELD_LABELS.get(k, k)}: {m}" if k != "__all__" else m
                           for k, m in e.errors.items()]

        serial = (raw.get("serial_no") or "").strip().lower()
        if serial and not errors:
            sk = (serial, data.get("make_id"), data.get("model_id"))
            if sk in seen_serials:
                warnings.append(f"Serial number repeated in this file (line {seen_serials[sk]})")
            seen_serials.setdefault(sk, row.line_no)

        if errors:
            action = ImportAction.REJECT
        elif asset is None:
            action = ImportAction.ADD
        else:
            action = ImportAction.CHANGE if changes else ImportAction.UNCHANGED
        row.action, row.errors, row.warnings = action.value, errors or None, warnings or None
        row.changes = changes or None
        row.asset_id = asset.id if asset is not None else None
        counts[action.value] += 1

    batch.counts = counts
    db.session.flush()
    return Analysis(rows, sorted(resolver.unknown.values(), key=lambda u: (u.column, u.raw)), counts)


# ----------------------------------------------------------------------------- mapping and commit

def save_mapping(batch: ImportBatch, choices: dict[str, str], unknown: list[Unknown], *, may_create: bool) -> int:
    """choices: {"<kind>|<raw>": "<id>" | "new" | ""}. Saves aliases so the next import
    maps the same spelling automatically. Returns number of values mapped."""
    n = 0
    for u in unknown:
        choice = (choices.get(f"{u.kind}|{u.raw}") or "").strip()
        if not choice:
            continue
        model = MASTER_MODELS[u.column]
        if choice == "new":
            if not may_create:
                continue
            obj = _create_master(u)
            target_id = obj.id
        else:
            try:
                target_id = int(choice)
            except ValueError:
                continue
            obj = db.session.get(model, target_id)
            if obj is None or not obj.active:
                continue
            if u.column == "model" and obj.make_id != int(u.kind.split(":")[1]):
                continue
            if u.column == "sub_category" and obj.parent_id != int(u.kind.split(":")[1]):
                continue
        if choice != "new":
            db.session.add(ImportAlias(kind=u.kind, raw_value=u.raw, target_id=target_id))
        n += 1
    db.session.flush()
    return n


def _create_master(u: Unknown):
    """Explicit 'create new' chosen by a user who manages masters (never automatic)."""
    name = u.value.strip()
    if u.column == "department":
        obj = Department(name=name)
    elif u.column == "location":
        obj = Location(building=name)
    elif u.column == "category":
        obj = Category(name=name, code=re.sub(r"[^A-Z0-9]", "", name.upper())[:10] or None)
    elif u.column == "sub_category":
        obj = Category(name=name, parent_id=int(u.kind.split(":")[1]),
                       code=re.sub(r"[^A-Z0-9]", "", name.upper())[:10] or None)
        parent = db.session.get(Category, obj.parent_id)
        obj.asset_class = parent.asset_class
    elif u.column == "make":
        obj = Make(name=name)
    elif u.column == "model":
        obj = AssetModel(name=name, make_id=int(u.kind.split(":")[1]))
    else:
        obj = Supplier(name=name)
    db.session.add(obj)
    db.session.flush()
    return obj


def commit(batch: ImportBatch, *, user_id: int) -> dict:
    if batch.status != ImportStatus.PREVIEW.value:
        raise ImportFileError("This import was already confirmed or cancelled.")
    result = analyse(batch)  # re-check against the register as it is now
    added = changed = 0
    with audit.audit_context(import_batch=batch.id):
        for row in result.rows:
            if row.action not in (ImportAction.ADD.value, ImportAction.CHANGE.value):
                continue
            data, _ = _row_data(row.raw, Resolver(), row.line_no)
            note = f"Import #{batch.id}, line {row.line_no}"
            if row.action == ImportAction.ADD.value:
                present = [f for f, v in data.items() if v not in ("", None)]
                asset, _ = asset_svc.create(data, user_id=user_id, fields=present, event_type=EventType.IMPORTED,
                                            import_batch_id=batch.id, note=note)
                db.session.flush()
                row.asset_id = asset.id
                added += 1
            else:
                asset = db.session.get(Asset, row.asset_id)
                fields = set(row.changes or {})
                asset_svc.update(asset, data, allowed=fields - asset_svc.PLACEMENT_FIELDS)
                if fields & asset_svc.PLACEMENT_FIELDS:
                    dept = data.get("department_id") if "department_id" in fields else asset.department_id
                    loc = data.get("location_id") if "location_id" in fields else asset.location_id
                    asset_svc.move(asset, department_id=dept or None, location_id=loc or None, note=note)
                changed += 1
    batch.status = ImportStatus.COMMITTED.value
    batch.committed_at = utcnow()
    counts = {**result.counts, "added": added, "changed": changed}
    batch.counts = counts
    audit.log("import.commit", entity=batch, summary=f"{batch.filename}: {added} added, {changed} changed, "
              f"{result.counts['reject']} rejected", context={"counts": counts})
    return counts


# ----------------------------------------------------------------------------- files

def error_file(batch: ImportBatch) -> bytes:
    """Every rejected row with its reasons, in the original columns (FR-23 AC)."""
    out = io.StringIO()
    w = csv.writer(out)
    first = batch.rows.first()
    cols = list(first.raw.keys()) if first is not None else TEMPLATE_COLUMNS
    w.writerow(["line", *cols, "reasons"])
    for r in batch.rows.filter(ImportRow.action == ImportAction.REJECT.value):
        w.writerow([r.line_no, *[safe_cell(r.raw.get(c, "")) for c in cols], "; ".join(r.errors or [])])
    return out.getvalue().encode("utf-8-sig")


def safe_cell(v):
    """Stop spreadsheet formula injection when exported files are opened in Excel."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def template_workbook() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Assets"
    ws.append(TEMPLATE_COLUMNS)
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="0D3B45")
    ws.append(["", "Infusion pump", "Medical equipment", "", "B. Braun", "Infusomat Space", "SN12345", "",
               "PO/2026/001", "INV-778", "01-04-2026", "01-04-2026", "85000.00", "Hospital funds", "", "05-04-2026",
               "05-04-2026", "04-04-2028", "High", "", "", "", "MDR/123", "ICU", "", "Sister In-charge ICU", "", ""])
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = 18
    info = wb.create_sheet("Instructions")
    for line in [
        "One row per asset. Keep the column names in row 1; columns may be left out or reordered.",
        "tag: leave blank for a new asset to get an automatic tag. An existing tag updates that asset.",
        "Dates: DD-MM-YYYY. Cost: number only, no commas needed (e.g. 85000.00).",
        "category, department, location, make, model, supplier must match the lists in the 'Lists' sheet.",
        "Unknown names are not created automatically: the preview lets you map them to the right entry.",
        "Blank cells do not erase existing values unless you tick 'Blank cells erase values' on upload.",
        "criticality: High, Medium or Low.",
        "NEVER put passwords or BitLocker recovery keys in any column. Such files are refused.",
        "Delete the example row before uploading.",
    ]:
        info.append([line])
    info.column_dimensions["A"].width = 110
    lists = wb.create_sheet("Lists")
    cols = {
        "category": [c.name for c in db.session.execute(select(Category).where(Category.active.is_(True), Category.parent_id.is_(None))).scalars()],
        "department": [d.name for d in db.session.execute(select(Department).where(Department.active.is_(True))).scalars()],
        "location": [lc.name for lc in db.session.execute(select(Location).where(Location.active.is_(True))).scalars()],
        "make": [m.name for m in db.session.execute(select(Make).where(Make.active.is_(True))).scalars()],
        "supplier": [s.name for s in db.session.execute(select(Supplier).where(Supplier.active.is_(True))).scalars()],
    }
    lists.append(list(cols))
    for i in range(max((len(v) for v in cols.values()), default=0)):
        lists.append([sorted(v)[i] if i < len(v) else "" for v in cols.values()])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
