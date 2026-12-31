"""Warranty and AMC / CMC claims, and vendor scorecards (EAMS FRS FR-5.3).

A claim is logged with the vendor under the asset's warranty or under a contract that covers it.
The vendor's attendance is measured against the contract's response time. Claims are resolved
(with any amount recovered) and closed, or rejected (final)."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from ..extensions import db
from ..models import Asset, Contract, ServiceClaim, Supplier, Ticket
from ..models.mixins import utcnow
from ..utils import local_date
from .common import RuleError, next_number


def _money(raw, field: str) -> Decimal | None:
    if raw in (None, ""):
        return None
    try:
        v = Decimal(str(raw).replace(",", "").strip()).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise RuleError({field: "Enter an amount in rupees."}) from None
    if v < 0:
        raise RuleError({field: "The amount cannot be negative."})
    return v


def coverage(asset: Asset, on=None) -> list[tuple[str, int | None, str]]:
    """What a claim can be made under today: [(basis, contract id, label)]."""
    from .common import today
    on = on or today()
    out = []
    if asset.warranty_end and asset.warranty_end >= on and asset.supplier_id:
        out.append(("warranty", None, f"Warranty with {asset.supplier.name} to {asset.warranty_end:%d-%m-%Y}"))
    for c in db.session.execute(select(Contract).where(Contract.active.is_(True), Contract.start_date <= on,
                                                       Contract.end_date >= on)).scalars():
        if any(a.id == asset.id for a in c.assets):
            out.append(("contract", c.id, f"{c.contract_type} {c.number} with {c.supplier.name} to {c.end_date:%d-%m-%Y}"))
    return out


def log(asset: Asset, *, basis: str, description: str, user_id: int | None, contract_id=None, ticket_id=None,
        vendor_reference: str | None = None, amount_claimed=None) -> ServiceClaim:
    from .common import today
    description = " ".join((description or "").split())
    if len(description) < 5:
        raise RuleError({"description": "Describe the fault being claimed."})
    contract = None
    if basis == "warranty":
        if not asset.warranty_end or asset.warranty_end < today():
            raise RuleError("This asset is not under warranty today.")
        if not asset.supplier_id:
            raise RuleError("Record the supplier on the asset before claiming under warranty.")
        supplier_id = asset.supplier_id
    elif basis == "contract":
        contract = db.session.get(Contract, int(contract_id)) if str(contract_id or "").isdigit() else None
        if contract is None or not contract.active or not (contract.start_date <= today() <= contract.end_date):
            raise RuleError({"contract_id": "Choose a contract that is in force today."})
        if not any(a.id == asset.id for a in contract.assets):
            raise RuleError({"contract_id": "This contract does not cover the asset."})
        supplier_id = contract.supplier_id
    else:
        raise RuleError({"basis": "Choose warranty or contract."})
    ticket = None
    if ticket_id not in (None, ""):
        ticket = db.session.get(Ticket, int(ticket_id)) if str(ticket_id).isdigit() else None
        if ticket is None or ticket.asset_id != asset.id:
            raise RuleError("The breakdown ticket is for a different asset.")
    c = ServiceClaim(number=next_number(ServiceClaim, "CLM"), basis=basis, asset_id=asset.id, supplier_id=supplier_id,
                     contract_id=contract.id if contract else None, ticket_id=ticket.id if ticket else None,
                     description=description, vendor_reference=" ".join((vendor_reference or "").split())[:100] or None,
                     logged_at=utcnow(), status="open", amount_claimed=_money(amount_claimed, "amount_claimed"),
                     logged_by_id=user_id)
    db.session.add(c)
    db.session.flush()
    return c


def _when(at: datetime | None, claim: ServiceClaim) -> datetime:
    at = at or utcnow()
    if at < claim.logged_at:
        raise RuleError("That is before the claim was logged.")
    if at > utcnow():
        raise RuleError("That time is in the future.")
    return at


def attend(c: ServiceClaim, *, at: datetime | None = None, vendor_reference: str | None = None) -> None:
    if c.status != "open":
        raise RuleError("Only an open claim can be marked attended.")
    c.attended_at, c.status = _when(at, c), "attended"
    if vendor_reference:
        c.vendor_reference = " ".join(vendor_reference.split())[:100]


def resolve(c: ServiceClaim, *, recovered=None, note: str = "", at: datetime | None = None) -> None:
    if c.status not in ("open", "attended"):
        raise RuleError("This claim is already settled.")
    c.attended_at = c.attended_at or _when(at, c)
    c.resolved_at, c.status = _when(at, c), "resolved"
    c.amount_recovered = _money(recovered, "amount_recovered")
    c.outcome_note = " ".join((note or "").split()) or None


def reject(c: ServiceClaim, *, note: str) -> None:
    if c.status not in ("open", "attended"):
        raise RuleError("This claim is already settled.")
    note = " ".join((note or "").split())
    if len(note) < 3:
        raise RuleError({"note": "Record the vendor's reason for rejecting the claim."})
    c.status, c.outcome_note, c.resolved_at = "rejected", note, utcnow()


def close(c: ServiceClaim) -> None:
    """Close a resolved claim once the fix is confirmed. A rejected claim is already final."""
    if c.status != "resolved":
        raise RuleError("Only a resolved claim can be closed.")
    c.status = "closed"


def scorecard(supplier_ids=None) -> list[dict]:
    """Per vendor: claims, response against contract SLA, resolution time, rejections, recoveries, visits."""
    from .control import contract_visit_status
    stmt = select(Supplier)
    if supplier_ids is not None:
        stmt = stmt.where(Supplier.id.in_(supplier_ids))
    claims_by = {}
    for c in db.session.execute(select(ServiceClaim)).scalars():
        claims_by.setdefault(c.supplier_id, []).append(c)
    contracts_by = {}
    for k in db.session.execute(select(Contract)).scalars():
        contracts_by.setdefault(k.supplier_id, []).append(k)
    out = []
    for s in db.session.execute(stmt.order_by(Supplier.name)).scalars():
        cl, ks = claims_by.get(s.id, []), contracts_by.get(s.id, [])
        if not cl and not ks:
            continue
        responded = [c.response_hours for c in cl if c.response_hours is not None]
        judged = [c.response_met for c in cl if c.response_met is not None]
        resolved = [(local_date(c.resolved_at) - local_date(c.logged_at)).days for c in cl
                    if c.resolved_at and c.status in ("resolved", "closed")]
        settled = [c for c in cl if c.status in ("resolved", "rejected", "closed")]
        visits = [contract_visit_status(k) for k in ks if k.active]
        expected, done = sum(v["expected"] for v in visits), sum(min(v["done"], v["expected"]) for v in visits)
        out.append({
            "supplier": s, "claims": len(cl), "open": sum(c.status in ("open", "attended") for c in cl),
            "avg_response_h": round(sum(responded) / len(responded), 1) if responded else None,
            "sla_met_pct": round(100 * sum(judged) / len(judged), 1) if judged else None,
            "avg_resolution_d": round(sum(resolved) / len(resolved), 1) if resolved else None,
            "rejected_pct": round(100 * sum(c.status == "rejected" for c in settled) / len(settled), 1)
            if settled else None,
            "claimed": sum((c.amount_claimed or 0 for c in cl), Decimal(0)),
            "recovered": sum((c.amount_recovered or 0 for c in cl), Decimal(0)),
            "contracts": sum(1 for k in ks if k.active), "visits_expected": expected, "visits_done": done,
            "visit_pct": round(100 * done / expected, 1) if expected else None,
        })
    return out
