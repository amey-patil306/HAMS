"""FR-09 transfers, FR-10 physical verification, FR-11 condemnation and disposal,
FR-14 contract visit tracking."""
from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select

from ..extensions import db
from ..models import (Asset, AssetStatus, Attachment, Contract, Department, Disposal, DisposalStatus, EventType,
                      Location, Role, Transfer, TransferStatus, Verification, VerificationScan)
from ..models.mixins import utcnow
from . import assets as asset_svc
from . import settings
from .common import RuleError, event, set_status, today

# ----------------------------------------------------------------------------- transfers (FR-09)

MOVABLE = (AssetStatus.IN_STORE.value, AssetStatus.IN_USE.value)


def request_transfer(asset: Asset, *, to_department_id: int, to_location_id: int | None, reason: str,
                     receiver_name: str | None, is_loan: bool, return_due: date | None, user_id: int) -> Transfer:
    if asset.status not in MOVABLE:
        raise RuleError(f"A {asset.status_label.lower()} asset cannot be transferred.")
    dept = db.session.get(Department, to_department_id) if to_department_id else None
    if dept is None or not dept.active:
        raise RuleError("Choose the receiving department.")
    if dept.id == asset.department_id:
        raise RuleError("The asset is already in that department. Use Move to change its location.")
    loc = db.session.get(Location, to_location_id) if to_location_id else None
    if loc is not None and loc.department_id and loc.department_id != dept.id:
        raise RuleError("That location belongs to another department.")
    if len((reason or "").strip()) < 3:
        raise RuleError("Give the reason for the transfer.")
    if is_loan and (not return_due or return_due <= today()):
        raise RuleError("A loan needs a return date in the future.")
    if db.session.execute(select(Transfer.id).where(Transfer.asset_id == asset.id,
                                                    Transfer.status == TransferStatus.PENDING.value)).first():
        raise RuleError("A transfer for this asset is already waiting for acceptance.")
    t = Transfer(asset=asset, from_department_id=asset.department_id, from_location_id=asset.location_id,
                 from_status=asset.status, to_department_id=dept.id, to_location_id=loc.id if loc else None,
                 reason=reason.strip(), receiver_name=(receiver_name or "").strip() or None, is_loan=is_loan,
                 return_due=return_due if is_loan else None, requested_by_id=user_id,
                 status=TransferStatus.PENDING.value)
    db.session.add(t)
    set_status(asset, AssetStatus.IN_TRANSIT, EventType.TRANSFER,
               f"{'Loan' if is_loan else 'Transfer'} requested to {dept.name}: {reason.strip()}")
    return t


def can_decide(user, t: Transfer) -> bool:
    if user.role == Role.ADMIN.value:
        return True
    if user.id == t.requested_by_id:
        return False
    if user.role == Role.STORE.value:
        return True
    return user.role == Role.INCHARGE.value and t.to_department_id in user.department_ids


def decide(t: Transfer, *, user, accept: bool, note: str | None) -> None:
    if t.status != TransferStatus.PENDING.value:
        raise RuleError("This transfer was already decided.")
    if not can_decide(user, t):
        raise RuleError("Only the receiving department's In-charge (or the Store) can accept or reject.")
    a = t.asset
    t.decided_by_id, t.decided_at, t.decision_note = user.id, utcnow(), (note or "").strip() or None
    if accept:
        t.status = TransferStatus.ACCEPTED.value
        a.status = t.from_status  # leave In transit; move() then sets In use / In store from the new place
        asset_svc.move(a, department_id=t.to_department_id, location_id=t.to_location_id,
                       person=t.receiver_name, note=f"Transfer accepted by {user.full_name}")
    else:
        if len((note or "").strip()) < 3:
            raise RuleError("Give the reason for rejecting.")
        t.status = TransferStatus.REJECTED.value
        set_status(a, AssetStatus(t.from_status), EventType.TRANSFER, f"Transfer rejected: {note.strip()}")


def cancel_transfer(t: Transfer, *, user) -> None:
    if t.status != TransferStatus.PENDING.value:
        raise RuleError("Only a pending transfer can be cancelled.")
    if user.id != t.requested_by_id and user.role != Role.ADMIN.value:
        raise RuleError("Only the requester can cancel.")
    t.status = TransferStatus.CANCELLED.value
    set_status(t.asset, AssetStatus(t.from_status), EventType.TRANSFER, "Transfer cancelled")


def return_loan(t: Transfer, *, note: str | None) -> None:
    if not t.is_loan or t.status != TransferStatus.ACCEPTED.value:
        raise RuleError("Only an accepted loan can be returned.")
    a = t.asset
    asset_svc.move(a, department_id=t.from_department_id, location_id=t.from_location_id,
                   note="Loan returned" + (f": {note}" if note else ""))
    t.status, t.returned_at = TransferStatus.RETURNED.value, utcnow()


def overdue_loans():
    return select(Transfer).where(Transfer.is_loan.is_(True), Transfer.status == TransferStatus.ACCEPTED.value,
                                  Transfer.return_due < today())


# ----------------------------------------------------------------------------- verification (FR-10)

def start_verification(*, department_id: int | None, location_id: int | None, user_id: int) -> Verification:
    if not department_id and not location_id:
        raise RuleError("Choose a department or a location to verify.")
    v = Verification(department_id=department_id or None, location_id=location_id or None, started_by_id=user_id,
                     status="open")
    db.session.add(v)
    db.session.flush()
    return v


def expected_assets(v: Verification) -> list[Asset]:
    stmt = select(Asset).where(Asset.status.notin_([AssetStatus.DISPOSED.value]))
    stmt = stmt.where(Asset.location_id == v.location_id) if v.location_id else stmt.where(Asset.department_id == v.department_id)
    return list(db.session.execute(stmt.order_by(Asset.tag)).scalars())


def record_scan(v: Verification, code: str, *, user_id: int) -> tuple[Asset, str]:
    if v.status != "open":
        raise RuleError("This verification is signed off and frozen.")
    a = asset_svc.find_by_code(code)
    if a is None:
        raise RuleError(f"No asset found for '{code}'.")
    if any(s.asset_id == a.id for s in v.scans):
        return a, "already"
    in_scope = (a.location_id == v.location_id) if v.location_id else (a.department_id == v.department_id)
    result = "found" if in_scope else "elsewhere"
    db.session.add(VerificationScan(verification=v, asset=a, scanned_by_id=user_id, result=result))
    a.last_seen_at, a.last_seen_location, a.last_seen_by_id = utcnow(), v.scope_label[:200], user_id
    event(a, EventType.VERIFIED, note=f"Verification #{v.id} ({v.scope_label}): "
          + ("found" if in_scope else "found here but belongs elsewhere"))
    return a, result


def verification_result(v: Verification) -> dict:
    if v.frozen_result:
        return v.frozen_result
    from ..utils import fmt_datetime

    def row(a, s=None):
        return {"id": a.id, "tag": a.tag, "name": a.name,
                "department": a.department.name if a.department else "",
                "location": a.location.name if a.location else "",
                "time": fmt_datetime(s.scanned_at) if s else "",
                "by": s.scanned_by.full_name if s and s.scanned_by else ""}
    scanned = {s.asset_id: s for s in v.scans}
    found = [row(s.asset, s) for s in v.scans if s.result == "found"]
    elsewhere = [row(s.asset, s) for s in v.scans if s.result == "elsewhere"]
    not_found = [row(a) for a in expected_assets(v) if a.id not in scanned]
    return {"found": found, "elsewhere": elsewhere, "not_found": not_found}


def sign_off(v: Verification, *, user, remarks: str | None) -> None:
    if v.status != "open":
        raise RuleError("Already signed off.")
    if user.role == Role.INCHARGE.value and v.department_id and v.department_id not in user.department_ids:
        raise RuleError("Only that department's In-charge can sign off.")
    v.frozen_result = verification_result(v)
    v.status, v.signed_by_id, v.signed_at = "signed_off", user.id, utcnow()
    v.remarks = (remarks or "").strip() or None


# ----------------------------------------------------------------------------- disposal (FR-11)

def finance_limit() -> Decimal:
    try:
        return Decimal(settings.get("finance_approval_limit") or "50000")
    except Exception:
        return Decimal("50000")


def request_disposal(asset: Asset, *, reason: str, assessment: str, user_id: int) -> Disposal:
    from .depreciation import current_book_value
    if asset.status in (AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value, AssetStatus.IN_TRANSIT.value):
        raise RuleError(f"A {asset.status_label.lower()} asset cannot be put up for disposal.")
    if db.session.execute(select(Disposal.id).where(Disposal.asset_id == asset.id, Disposal.status.in_(
            [DisposalStatus.REQUESTED.value, DisposalStatus.APPROVED.value]))).first():
        raise RuleError("A disposal request for this asset is already open.")
    if len((reason or "").strip()) < 5 or len((assessment or "").strip()) < 5:
        raise RuleError("Give the reason and the engineer's assessment.")
    bv = current_book_value(asset)
    d = Disposal(asset=asset, reason=reason.strip(), engineer_assessment=assessment.strip(), book_value=bv,
                 finance_required=bool(bv is not None and bv > finance_limit()), requested_by_id=user_id,
                 status=DisposalStatus.REQUESTED.value)
    db.session.add(d)
    event(asset, EventType.DISPOSAL, note=f"Condemnation requested: {reason.strip()[:150]}")
    return d


def decide_disposal(d: Disposal, *, user, approve: bool, note: str | None) -> None:
    if d.status != DisposalStatus.REQUESTED.value:
        raise RuleError("Already decided.")
    if user.id == d.requested_by_id:
        raise RuleError("The requester cannot approve their own disposal request.")
    if approve and d.finance_required and user.role != Role.FINANCE.value:
        raise RuleError(f"Book value is above ₹{finance_limit():,.0f}: Finance must approve this request.")
    d.approved_by_id, d.approved_at, d.decision_note = user.id, utcnow(), (note or "").strip() or None
    if approve:
        d.status = DisposalStatus.APPROVED.value
        set_status(d.asset, AssetStatus.CONDEMNED, EventType.DISPOSAL, f"Condemned, approved by {user.full_name}")
    else:
        if len((note or "").strip()) < 3:
            raise RuleError("Give the reason for rejecting.")
        d.status = DisposalStatus.REJECTED.value


def complete_disposal(d: Disposal, *, user, method: str, disposal_date: date, value_realised, buyer: str | None,
                      data_wipe_confirmed: bool, data_wipe_note: str | None) -> None:
    if d.status != DisposalStatus.APPROVED.value:
        raise RuleError("Only an approved request can be completed.")
    if method not in DISPOSAL_METHODS:
        raise RuleError("Choose the disposal method.")
    if disposal_date > today():
        raise RuleError("Disposal date cannot be in the future.")
    has_cert = db.session.execute(select(Attachment.id).where(
        Attachment.entity_type == "disposal", Attachment.entity_id == d.id, Attachment.kind == "certificate",
        Attachment.superseded_by_id.is_(None))).first()
    if not has_cert:
        raise RuleError("Upload the disposal certificate first.")
    if d.asset.category and d.asset.category.asset_class == "it" and not data_wipe_confirmed:
        raise RuleError("IT assets need confirmation that all data was wiped or the drive destroyed.")
    d.method, d.disposal_date, d.buyer = method, disposal_date, (buyer or "").strip() or None
    d.value_realised = asset_svc.parse_decimal(value_realised) if value_realised not in (None, "") else Decimal("0")
    d.data_wipe_confirmed, d.data_wipe_note = data_wipe_confirmed, (data_wipe_note or "").strip() or None
    d.completed_by_id = user.id
    d.status = DisposalStatus.DISPOSED.value
    set_status(d.asset, AssetStatus.DISPOSED, EventType.DISPOSAL,
               f"Disposed by {DISPOSAL_METHODS[method]} on {disposal_date:%d-%m-%Y}")


DISPOSAL_METHODS = {"scrap": "scrap", "auction": "auction", "buyback": "buy-back", "donation": "donation",
                    "vendor": "return to vendor", "ewaste": "authorised e-waste recycler"}


# ----------------------------------------------------------------------------- contracts (FR-14)

def contract_visit_status(c: Contract) -> dict:
    """Visits expected so far (pro rata) vs. recorded; missed visits are listed in alerts and reports."""
    end = min(today(), c.end_date)
    days = max(0, (end - c.start_date).days)
    expected = int(c.visits_per_year * days / 365) if c.visits_per_year else 0
    done = len(c.visits)
    return {"expected": expected, "done": done, "missed": max(0, expected - done),
            "days_left": (c.end_date - today()).days}
