"""Parent-child assets, recommended spares BOM and document links (EAMS FRS FR-1.3).

* A component or sub-assembly (a sensor, a probe, a UPS battery bank) can be installed in a parent
  asset. Loops are refused. Installing and removing are recorded on both assets' history.
* A safety-critical parent is held when an installed component's calibration is overdue
  (calibration dependency; see services/calibration.py).
* Recommended spares are listed per model (every asset of it) or per asset, with the stock on hand.
* Documents (manuals, SOPs, work instructions, drawings) are links into the document management
  system. A new revision of the same title supersedes the old link, which stays on record.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from sqlalchemy import func, select

from ..extensions import db
from ..models import DOC_KINDS, Asset, AssetStatus, BomLine, DocumentLink, EventType, Part
from .common import RuleError, event

GONE = (AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value)


# ----------------------------------------------------------------------------- parent / components

def ancestors(asset: Asset) -> list[Asset]:
    out, seen, cur = [], {asset.id}, asset.parent
    while cur is not None and cur.id not in seen:
        out.append(cur)
        seen.add(cur.id)
        cur = cur.parent
    return out


def descendants(asset: Asset) -> list[Asset]:
    out, stack, seen = [], list(asset.components), {asset.id}
    while stack:
        a = stack.pop()
        if a.id in seen:
            continue
        seen.add(a.id)
        out.append(a)
        stack.extend(a.components)
    return out


def set_parent(asset: Asset, parent: Asset | None, *, note: str = "") -> None:
    note = " ".join((note or "").split())
    if parent is None:
        if asset.parent is None:
            raise RuleError("This asset is not installed in another asset.")
        old = asset.parent
        asset.parent, asset.parent_id = None, None
        event(asset, EventType.COMPONENT, note=f"Removed from {old.tag}" + (f": {note}" if note else ""))
        event(old, EventType.COMPONENT, note=f"Component {asset.tag} removed" + (f": {note}" if note else ""))
        return
    if parent.id == asset.id:
        raise RuleError("An asset cannot be installed in itself.")
    if parent.status in GONE or asset.status in GONE:
        raise RuleError("Condemned or disposed assets cannot be linked.")
    if parent.id in {d.id for d in descendants(asset)}:
        raise RuleError(f"{parent.tag} is already a component of {asset.tag}; that would make a loop.")
    if asset.parent_id == parent.id:
        raise RuleError(f"Already installed in {parent.tag}.")
    old = asset.parent
    asset.parent, asset.parent_id = parent, parent.id
    event(asset, EventType.COMPONENT, note=f"Installed in {parent.tag}" + (f" (moved from {old.tag})" if old else "")
          + (f": {note}" if note else ""))
    event(parent, EventType.COMPONENT, note=f"Component {asset.tag} installed" + (f": {note}" if note else ""))


# ----------------------------------------------------------------------------- recommended spares

def _qty(raw) -> Decimal:
    try:
        q = Decimal(str(raw).strip())
    except (InvalidOperation, AttributeError):
        raise RuleError({"qty": "Enter the quantity."}) from None
    if q <= 0 or q > 100000:
        raise RuleError({"qty": "Enter a quantity above zero."})
    return q


def add_bom(*, part_id, qty, model_id: int | None = None, asset_id: int | None = None, note: str = "") -> BomLine:
    if bool(model_id) == bool(asset_id):
        raise RuleError("A BOM line belongs to a model or to one asset.")
    part = db.session.get(Part, int(part_id)) if str(part_id or "").isdigit() else None
    if part is None or not part.active:
        raise RuleError({"part_id": "Choose an active part."})
    dup = select(BomLine.id).where(BomLine.part_id == part.id,
                                   BomLine.model_id == model_id if model_id else BomLine.asset_id == asset_id)
    if db.session.execute(dup).first():
        raise RuleError(f"{part.code} is already on this BOM.")
    line = BomLine(model_id=model_id, asset_id=asset_id, part_id=part.id, qty=_qty(qty),
                   note=" ".join((note or "").split())[:200] or None)
    db.session.add(line)
    db.session.flush()
    return line


def bom_for(asset: Asset) -> list[dict]:
    from ..models import StockLot
    stmt = select(BomLine).where((BomLine.asset_id == asset.id) |
                                 ((BomLine.model_id == asset.model_id) if asset.model_id else False))
    out = []
    for line in db.session.execute(stmt).scalars():
        stock = db.session.execute(select(func.coalesce(func.sum(StockLot.qty), 0))
                                   .where(StockLot.part_id == line.part_id)).scalar_one()
        out.append({"line": line, "scope": "asset" if line.asset_id else "model", "on_hand": Decimal(stock)})
    return sorted(out, key=lambda r: r["line"].part.code.lower())


# ----------------------------------------------------------------------------- document links

def _url(raw: str) -> str:
    url = (raw or "").strip()
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.netloc or len(url) > 500:
        raise RuleError({"url": "Enter a full http:// or https:// link to the document."})
    return url


def add_document(*, kind: str, title: str, url: str, revision: str = "", model_id: int | None = None,
                 asset_id: int | None = None, user_id: int | None = None) -> DocumentLink:
    if bool(model_id) == bool(asset_id):
        raise RuleError("A document belongs to a model or to one asset.")
    if kind not in DOC_KINDS:
        raise RuleError({"kind": "Choose the document type."})
    title = " ".join((title or "").split())[:200]
    if len(title) < 3:
        raise RuleError({"title": "Give the document a title."})
    doc = DocumentLink(kind=kind, title=title, url=_url(url), revision=" ".join((revision or "").split())[:30] or None,
                       model_id=model_id, asset_id=asset_id, added_by_id=user_id)
    db.session.add(doc)
    db.session.flush()
    same = select(DocumentLink).where(DocumentLink.id != doc.id, DocumentLink.superseded_by_id.is_(None),
                                      func.lower(DocumentLink.title) == title.lower(),
                                      DocumentLink.model_id == model_id if model_id else DocumentLink.asset_id == asset_id)
    for old in db.session.execute(same).scalars():
        old.superseded_by_id = doc.id
    return doc


def retire_document(doc: DocumentLink) -> None:
    if doc.superseded_by_id:
        raise RuleError("This link is already superseded.")
    doc.superseded_by_id = doc.id  # superseded by itself = withdrawn


def documents_for(asset: Asset, *, include_old: bool = False) -> list[DocumentLink]:
    stmt = select(DocumentLink).where((DocumentLink.asset_id == asset.id) |
                                      ((DocumentLink.model_id == asset.model_id) if asset.model_id else False))
    if not include_old:
        stmt = stmt.where(DocumentLink.superseded_by_id.is_(None))
    return list(db.session.execute(stmt.order_by(DocumentLink.kind, func.lower(DocumentLink.title),
                                                 DocumentLink.id.desc())).scalars())
