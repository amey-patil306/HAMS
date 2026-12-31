"""FRS FR-2.1 / FR-2.2: goods received notes and capital work in progress.

Money rules (all Decimal, rounded to paise):

* Tax-exclusive GRN: unit price is before GST. taxable = qty x price, GST = taxable x rate.
* Tax-inclusive GRN: unit price already contains GST. taxable = qty x price / (1 + rate).
* GST is part of an asset's cost unless the GRN says input-tax credit is claimable
  (healthcare services usually cannot claim it, so the default is "not claimable").
* Freight and installation charges are split over all lines in proportion to taxable
  value. Every split (charges over lines, a line's cost over its units) uses the
  largest-remainder method, so the parts always add up exactly to the whole.

Posting creates one asset per unit on each asset line, in status Pending commissioning
(CWIP). Consumable lines are received into the GRN's stock point at their landed unit cost.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetModel, AssetStatus, Category, Department, EventType, Grn, GrnLine, GrnStatus,
                      Location, Make, Part, StockPoint, Supplier)
from ..models.mixins import utcnow
from . import assets as asset_svc
from .common import RuleError, next_number, today

CENT = Decimal("0.01")
ZERO = Decimal("0.00")
TAX_MODES = {"exclusive": "Prices exclude GST", "inclusive": "Prices include GST"}
LINE_KINDS = {"asset": "Asset (one tag per unit)", "consumable": "Consumable / spare"}
MAX_QTY = 500  # per asset line; a bigger delivery is almost certainly a typing mistake
INVOICE_TOLERANCE = Decimal("1.00")  # rupees; rounding on supplier invoices


def q(v) -> Decimal:
    return Decimal(v).quantize(CENT, rounding=ROUND_HALF_UP)


def split(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Split ``total`` (paise-exact) in proportion to ``weights``; parts sum to ``total``."""
    total = q(total)
    if not weights:
        return []
    wsum = sum(weights)
    if wsum <= 0:  # nothing to weigh by: split evenly
        weights = [Decimal(1)] * len(weights)
        wsum = Decimal(len(weights))
    paise = int(total * 100)
    raw = [Decimal(paise) * w / wsum for w in weights]
    floors = [int(r.to_integral_value(rounding=ROUND_DOWN)) for r in raw]
    left = paise - sum(floors)
    order = sorted(range(len(raw)), key=lambda i: (raw[i] - floors[i], -i), reverse=True)
    for i in order[:left]:
        floors[i] += 1
    return [Decimal(p) / 100 for p in floors]


# ----------------------------------------------------------------------------- computation

@dataclass
class LineCalc:
    line: GrnLine
    gross: Decimal       # qty x unit price as entered
    taxable: Decimal
    tax: Decimal
    total: Decimal       # taxable + tax (what the supplier bills for the line)
    charges: Decimal     # share of freight + installation
    capital: Decimal     # cost to capitalise for the whole line
    unit_costs: list[Decimal] = field(default_factory=list)


@dataclass
class GrnCalc:
    lines: list[LineCalc]
    taxable: Decimal
    tax: Decimal
    charges: Decimal
    grand_total: Decimal      # what the invoice should say
    capital_assets: Decimal   # cost going into CWIP
    capital_consumables: Decimal
    invoice_difference: Decimal | None  # grand_total - invoice_total, if one was entered


def compute(grn: Grn) -> GrnCalc:
    calcs: list[LineCalc] = []
    for ln in grn.lines:
        rate = Decimal(ln.tax_percent or 0)
        gross = q(Decimal(ln.quantity) * Decimal(ln.unit_price))
        if grn.tax_mode == "inclusive":
            taxable = q(gross * 100 / (100 + rate))
            tax = gross - taxable
        else:
            taxable = gross
            tax = q(taxable * rate / 100)
        calcs.append(LineCalc(ln, gross, taxable, tax, taxable + tax, ZERO, ZERO))
    charges = q(Decimal(grn.freight or 0) + Decimal(grn.installation or 0))
    for c, share in zip(calcs, split(charges, [c.taxable for c in calcs])):
        c.charges = share
        c.capital = c.taxable + (ZERO if grn.itc_claimable else c.tax) + share
        c.unit_costs = split(c.capital, [Decimal(1)] * max(c.line.quantity, 1))
    taxable = sum((c.taxable for c in calcs), ZERO)
    tax = sum((c.tax for c in calcs), ZERO)
    grand = taxable + tax + charges
    diff = q(grand - Decimal(grn.invoice_total)) if grn.invoice_total is not None else None
    return GrnCalc(calcs, taxable, tax, charges, grand,
                   sum((c.capital for c in calcs if c.line.is_asset), ZERO),
                   sum((c.capital for c in calcs if not c.line.is_asset), ZERO), diff)


# ----------------------------------------------------------------------------- draft editing

HEADER_FIELDS = ("supplier_id", "grn_date", "po_number", "invoice_number", "invoice_date", "tax_mode",
                 "itc_claimable", "freight", "installation", "invoice_total", "department_id", "location_id",
                 "stock_point_id", "notes")
LINE_FIELDS = ("kind", "description", "category_id", "sub_category_id", "make_id", "model_id", "quantity",
               "unit_price", "tax_percent", "warranty_months", "serials", "part_id", "batch_no", "expiry_date")


def _fk(model, raw, label: str, errors: dict, key: str, *, required=False):
    if raw in (None, ""):
        if required:
            errors[key] = f"{label} is required"
        return None
    try:
        obj = db.session.get(model, int(raw))
    except (TypeError, ValueError):
        obj = None
    if obj is None or not getattr(obj, "active", True):
        errors[key] = f"choose an active {label.lower()}"
        return None
    return obj.id


def _money(raw, key: str, errors: dict, *, required=False, default=None):
    if raw in (None, ""):
        if required:
            errors[key] = "required"
        return default
    try:
        return asset_svc.parse_decimal(raw)
    except ValueError as e:
        errors[key] = str(e)
        return default


def _int(raw, key: str, errors: dict, lo: int, hi: int, *, required=False):
    if raw in (None, ""):
        if required:
            errors[key] = "required"
        return None
    try:
        v = int(str(raw).strip())
    except ValueError:
        errors[key] = "must be a whole number"
        return None
    if not lo <= v <= hi:
        errors[key] = f"must be between {lo} and {hi}"
        return None
    return v


def _date(raw, key: str, errors: dict, *, required=False):
    if raw in (None, ""):
        if required:
            errors[key] = "required"
        return None
    try:
        return asset_svc.parse_date(raw)
    except ValueError as e:
        errors[key] = str(e)
        return None


def _text(raw, limit: int) -> str | None:
    v = " ".join(str(raw or "").split())
    return v[:limit] or None


def parse_serials(raw) -> list[str]:
    if isinstance(raw, list):
        items = raw
    else:
        items = str(raw or "").replace(",", "\n").splitlines()
    return [" ".join(s.split()) for s in items if s and s.strip()]


def save_draft(grn: Grn | None, header: dict, lines: list[dict], *, user_id: int) -> Grn:
    """Create or replace a draft GRN from form data. ``lines`` are dicts with LINE_FIELDS;
    completely blank rows are ignored. Raises RuleError with per-field messages."""
    if grn is not None and not grn.is_draft:
        raise RuleError("Only a draft GRN can be changed.")
    errors: dict[str, str] = {}
    h = {
        "supplier_id": _fk(Supplier, header.get("supplier_id"), "Supplier", errors, "supplier_id", required=True),
        "grn_date": _date(header.get("grn_date"), "grn_date", errors, required=True),
        "po_number": _text(header.get("po_number"), 60),
        "invoice_number": _text(header.get("invoice_number"), 60),
        "invoice_date": _date(header.get("invoice_date"), "invoice_date", errors),
        "tax_mode": header.get("tax_mode") if header.get("tax_mode") in TAX_MODES else "exclusive",
        "itc_claimable": str(header.get("itc_claimable", "")).lower() in ("1", "on", "true", "yes"),
        "freight": _money(header.get("freight"), "freight", errors, default=ZERO),
        "installation": _money(header.get("installation"), "installation", errors, default=ZERO),
        "invoice_total": _money(header.get("invoice_total"), "invoice_total", errors),
        "department_id": _fk(Department, header.get("department_id"), "Department", errors, "department_id"),
        "location_id": _fk(Location, header.get("location_id"), "Location", errors, "location_id"),
        "stock_point_id": _fk(StockPoint, header.get("stock_point_id"), "Stock point", errors, "stock_point_id"),
        "notes": (str(header.get("notes") or "").strip() or None),
    }
    if h["grn_date"] and h["grn_date"] > today():
        errors["grn_date"] = "cannot be in the future"
    if h["invoice_date"] and h["grn_date"] and h["invoice_date"] > h["grn_date"]:
        errors["invoice_date"] = "is after the GRN date"
    for k in ("po_number", "invoice_number", "notes"):
        if asset_svc.contains_secret(h[k]):
            errors[k] = "Passwords and recovery keys must not be recorded."

    parsed: list[dict] = []
    for i, raw in enumerate(lines, start=1):
        if not any(str(raw.get(f) or "").strip() for f in ("description", "category_id", "unit_price", "serials")):
            continue
        n = len(parsed) + 1
        pre = f"line{i}."
        kind = raw.get("kind") if raw.get("kind") in LINE_KINDS else "asset"
        ln = {
            "line_no": n, "kind": kind, "description": _text(raw.get("description"), 200),
            "category_id": _fk(Category, raw.get("category_id"), "Category", errors, pre + "category_id",
                               required=kind == "asset"),
            "sub_category_id": _fk(Category, raw.get("sub_category_id"), "Sub-category", errors, pre + "sub_category_id"),
            "make_id": _fk(Make, raw.get("make_id"), "Make", errors, pre + "make_id"),
            "model_id": _fk(AssetModel, raw.get("model_id"), "Model", errors, pre + "model_id"),
            "quantity": _int(raw.get("quantity") or 1, pre + "quantity", errors, 1, MAX_QTY if kind == "asset" else 100000),
            "unit_price": _money(raw.get("unit_price"), pre + "unit_price", errors, required=True),
            "tax_percent": _money(raw.get("tax_percent"), pre + "tax_percent", errors, default=ZERO),
            "warranty_months": _int(raw.get("warranty_months"), pre + "warranty_months", errors, 1, 240),
            "serials": parse_serials(raw.get("serials")) or None,
            "part_id": _fk(Part, raw.get("part_id"), "Part", errors, pre + "part_id"),
            "batch_no": _text(raw.get("batch_no"), 60),
            "expiry_date": _date(raw.get("expiry_date"), pre + "expiry_date", errors),
        }
        if not ln["description"]:
            errors[pre + "description"] = "required"
        if ln["tax_percent"] is not None and ln["tax_percent"] > 100:
            errors[pre + "tax_percent"] = "must be 0–100"
        if kind == "asset":
            cat = db.session.get(Category, ln["category_id"]) if ln["category_id"] else None
            if cat is not None and cat.parent_id is not None:
                errors[pre + "category_id"] = "choose a main category"
            if ln["sub_category_id"] and cat is not None:
                sub = db.session.get(Category, ln["sub_category_id"])
                if sub is None or sub.parent_id != cat.id:
                    errors[pre + "sub_category_id"] = f"is not a sub-category of {cat.name}"
            if ln["model_id"]:
                m = db.session.get(AssetModel, ln["model_id"])
                if ln["make_id"] and m.make_id != ln["make_id"]:
                    errors[pre + "model_id"] = "does not belong to the chosen make"
                ln["make_id"] = m.make_id
            serials = ln["serials"] or []
            if serials and ln["quantity"] and len(serials) != ln["quantity"]:
                errors[pre + "serials"] = f"{len(serials)} serial number(s) for quantity {ln['quantity']}"
            if len({s.lower() for s in serials}) != len(serials):
                errors[pre + "serials"] = "the same serial number is listed twice"
            ln["part_id"] = ln["batch_no"] = ln["expiry_date"] = None
        else:
            ln["serials"] = None
            ln["warranty_months"] = None
        if asset_svc.contains_secret(ln["description"]):
            errors[pre + "description"] = "Passwords and recovery keys must not be recorded."
        parsed.append(ln)
    if not parsed and not errors:
        errors["lines"] = "Add at least one line."
    if errors:
        raise RuleError(errors)

    if grn is None:
        grn = Grn(number=next_number(Grn, "GRN"), status=GrnStatus.DRAFT.value, created_by_id=user_id)
        db.session.add(grn)
    for k, v in h.items():
        setattr(grn, k, v)
    grn.lines.clear()
    db.session.flush()
    for ln in parsed:
        grn.lines.append(GrnLine(**ln))
    db.session.flush()
    return grn


# ----------------------------------------------------------------------------- post / cancel

def post(grn: Grn, *, user_id: int) -> list[Asset]:
    """Freeze the GRN and create one CWIP asset per unit on every asset line."""
    if not grn.is_draft:
        raise RuleError("This GRN is not a draft.")
    if not grn.lines:
        raise RuleError("The GRN has no lines.")
    calc = compute(grn)
    if calc.invoice_difference is not None and abs(calc.invoice_difference) > INVOICE_TOLERANCE:
        raise RuleError(f"Lines and charges total ₹{calc.grand_total:,.2f} but the invoice says "
                        f"₹{grn.invoice_total:,.2f}. Correct the GRN before posting.")
    created: list[Asset] = []
    errors: dict[str, str] = {}
    from . import stock as stock_svc
    for c in calc.lines:
        ln = c.line
        if not ln.is_asset:
            if ln.part_id is None:
                errors[f"line{ln.line_no}.part_id"] = f"Line {ln.line_no}: choose the spare part it is received as"
                continue
            if grn.stock_point_id is None:
                errors["stock_point_id"] = "Choose the stock point that receives the consumable lines."
                continue
            try:
                stock_svc.receive(ln.part, grn.stock_point, Decimal(ln.quantity), unit_cost=c.capital / ln.quantity,
                                  batch_no=ln.batch_no, expiry_date=ln.expiry_date, grn_line_id=ln.id,
                                  note=f"Received on {grn.number}, line {ln.line_no}")
            except RuleError as e:
                for f, msg in e.errors.items():
                    errors[f"line{ln.line_no}.{f}"] = f"Line {ln.line_no}: {msg}"
            continue
        serials = ln.serials or []
        for unit in range(ln.quantity):
            data = {"name": ln.description, "category_id": ln.category_id, "sub_category_id": ln.sub_category_id,
                    "make_id": ln.make_id, "model_id": ln.model_id,
                    "serial_no": serials[unit] if unit < len(serials) else None,
                    "supplier_id": grn.supplier_id, "po_number": grn.po_number,
                    "invoice_number": grn.invoice_number, "invoice_date": grn.invoice_date,
                    "purchase_date": grn.grn_date, "cost": c.unit_costs[unit],
                    "department_id": grn.department_id, "location_id": grn.location_id}
            try:
                asset, _ = asset_svc.create(
                    data, user_id=user_id, fields=list(data), event_type=EventType.RECEIVED,
                    note=f"Received on {grn.number}, line {ln.line_no}", confirm_warnings=True,
                    initial_status=AssetStatus.PENDING_COMMISSIONING, extra={"grn_line_id": ln.id})
            except asset_svc.AssetError as e:
                for f, msg in e.errors.items():
                    errors.setdefault(f"line{ln.line_no}.{f}",
                                      f"Line {ln.line_no}: {asset_svc.FIELD_LABELS.get(f, f)} {msg}")
                break
            created.append(asset)
    if errors:
        raise RuleError(errors)
    grn.status = GrnStatus.POSTED.value
    grn.posted_by_id = user_id
    grn.posted_at = utcnow()
    db.session.flush()
    return created


def cancel(grn: Grn) -> None:
    if not grn.is_draft:
        raise RuleError("Only a draft GRN can be cancelled. A posted GRN is part of the asset record.")
    grn.status = GrnStatus.CANCELLED.value


# ----------------------------------------------------------------------------- CWIP

def cwip_query():
    return select(Asset).where(Asset.status == AssetStatus.PENDING_COMMISSIONING.value)


def cwip_value(stmt=None) -> Decimal:
    base = (stmt if stmt is not None else cwip_query()).with_only_columns(func.coalesce(func.sum(Asset.cost), 0))
    return q(db.session.execute(base.order_by(None)).scalar_one())


def blank_line() -> dict:
    return {"kind": "asset", "quantity": 1, "tax_percent": "", "description": "", "unit_price": ""}


def line_dicts(grn: Grn) -> list[dict]:
    out = []
    for ln in grn.lines:
        d = {f: getattr(ln, f) for f in LINE_FIELDS}
        d["serials"] = "\n".join(ln.serials or [])
        out.append(d)
    return out


def default_grn_date() -> date:
    return today()
