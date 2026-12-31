"""Calibration control and out-of-tolerance impact (EAMS FRS FR-5.1, FR-5.2).

* A plan can carry numeric tolerances (nominal, min, max per reading). Completing the work records
  as-found and, where adjusted, as-left readings. The reading that counts for pass/fail is the
  as-left one if given, otherwise the as-found one.
* A calibration names its reference standard: an in-house instrument (itself an asset, which must be
  in calibration) or an external standard with a certificate that is valid on the day.
* Safety-critical equipment (High criticality, or a category marked safety-critical) whose
  calibration or electrical-safety check is overdue is put on QA hold automatically, and cannot be
  returned to service until it is calibrated.
* An as-found reading out of tolerance on a calibration opens an OOT investigation. Everything done
  since the last passing calibration is listed for QA review: calibrations performed with this
  instrument as the standard, and its period of use. QA can add procedures and lots / batches,
  decides each item, then closes the investigation with a conclusion.
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import select

from ..extensions import db
from ..models import (OOT_DECISIONS, OOT_IMPACT_KINDS, Asset, AssetStatus, EventType, OotImpact, OotInvestigation,
                      PlanType, User, WorkOrder)
from ..models.mixins import utcnow
from ..security import P, has_permission
from . import settings
from .common import RuleError, event, next_number, set_status, today

CAL_TYPES = (PlanType.CALIBRATION.value, PlanType.SAFETY.value)
HOLDABLE = (AssetStatus.IN_STORE.value, AssetStatus.IN_USE.value, AssetStatus.IDLE.value)
NOT_USABLE_AS_STANDARD = (AssetStatus.ON_HOLD.value, AssetStatus.OUT_OF_SERVICE.value, AssetStatus.CONDEMNED.value,
                          AssetStatus.DISPOSED.value, AssetStatus.MISSING.value, AssetStatus.PENDING_COMMISSIONING.value)


# ----------------------------------------------------------------------------- tolerances

def parse_measurements(text: str) -> list[dict]:
    """One reading per line: name | unit | nominal | min | max   (unit and nominal may be blank)."""
    out, seen = [], set()
    for n, line in enumerate((text or "").splitlines(), 1):
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) != 5:
            raise RuleError(f"Tolerance line {n}: use  name | unit | nominal | min | max")
        name, unit, nominal, lo, hi = parts
        if not name or name.lower() in seen:
            raise RuleError(f"Tolerance line {n}: give each reading a different name.")
        try:
            lo_d, hi_d = Decimal(lo), Decimal(hi)
            nom_d = Decimal(nominal) if nominal else None
        except InvalidOperation:
            raise RuleError(f"Tolerance line {n}: nominal, min and max must be numbers.") from None
        if lo_d > hi_d or (nom_d is not None and not lo_d <= nom_d <= hi_d):
            raise RuleError(f"Tolerance line {n}: min must not exceed max, and nominal must lie between them.")
        seen.add(name.lower())
        out.append({"name": name[:80], "unit": unit[:20], "nominal": nominal or None, "min": lo, "max": hi})
    return out


def format_measurements(ms: list[dict] | None) -> str:
    return "\n".join(f"{m['name']} | {m['unit']} | {m['nominal'] or ''} | {m['min']} | {m['max']}" for m in ms or [])


def _num(v, label: str) -> Decimal | None:
    if v in (None, ""):
        return None
    try:
        return Decimal(str(v).strip())
    except InvalidOperation:
        raise RuleError(f"{label}: enter a number.") from None


def evaluate(measurements: list[dict], raw: dict[str, tuple]) -> tuple[dict, bool, bool]:
    """-> (readings, any reading failing after adjustment, any as-found reading out of tolerance)."""
    readings, fail, oot = {}, False, False
    for m in measurements or []:
        found_raw, left_raw = raw.get(m["name"], (None, None))
        found = _num(found_raw, f"{m['name']} as found")
        left = _num(left_raw, f"{m['name']} as left")
        if found is None:
            raise RuleError(f"Enter the as-found reading for {m['name']}.")
        lo, hi = Decimal(m["min"]), Decimal(m["max"])
        found_ok = lo <= found <= hi
        left_ok = None if left is None else lo <= left <= hi
        readings[m["name"]] = {"found": str(found), "left": None if left is None else str(left),
                               "found_ok": found_ok, "left_ok": left_ok}
        oot |= not found_ok
        fail |= not (left_ok if left is not None else found_ok)
    return readings, fail, oot


# ----------------------------------------------------------------------------- due status and holds

def is_safety_critical(asset: Asset) -> bool:
    if asset.criticality == "High":
        return True
    return any(c is not None and c.safety_critical for c in (asset.category, asset.sub_category))


def _grace() -> int:
    try:
        return max(0, int(settings.get("calibration_grace_days") or 0))
    except ValueError:
        return 0


def overdue(asset: Asset, on: date | None = None) -> list[str]:
    """Reasons this asset's calibration / safety checks are out of date (empty when current)."""
    cutoff = (on or today()) - timedelta(days=_grace())
    reasons = []
    for wo in db.session.execute(select(WorkOrder).where(
            WorkOrder.asset_id == asset.id, WorkOrder.plan_type.in_(CAL_TYPES), WorkOrder.status == "open",
            WorkOrder.due_date < cutoff)).scalars():
        reasons.append(f"{wo.type_label} {wo.number} was due {wo.due_date:%d-%m-%Y}")
    latest: dict[int, WorkOrder] = {}
    for wo in db.session.execute(select(WorkOrder).where(
            WorkOrder.asset_id == asset.id, WorkOrder.plan_type.in_(CAL_TYPES), WorkOrder.status == "done")
            .order_by(WorkOrder.completed_on, WorkOrder.id)).scalars():
        latest[wo.plan_id] = wo
    for wo in latest.values():
        if wo.certificate_expires_on and wo.certificate_expires_on < cutoff:
            reasons.append(f"{wo.type_label} certificate {wo.certificate_no or wo.number} expired "
                           f"{wo.certificate_expires_on:%d-%m-%Y}")
    return reasons


def overdue_with_components(asset: Asset, on: date | None = None) -> list[str]:
    """Own overdue checks plus those of installed components (FRS FR-1.3 calibration dependencies)."""
    from .hierarchy import descendants
    reasons = overdue(asset, on)
    for c in descendants(asset):
        if c.status not in (AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value):
            reasons += [f"component {c.tag}: {r}" for r in overdue(c, on)]
    return reasons


def blocked_reason(asset: Asset) -> str | None:
    if not is_safety_critical(asset):
        return None
    reasons = overdue_with_components(asset)
    return ("Safety-critical equipment with overdue calibration cannot be put back in service: "
            + "; ".join(reasons) + ".") if reasons else None


def enforce(on: date | None = None) -> int:
    """Put safety-critical in-service assets with overdue calibration on QA hold. Safe to re-run."""
    cutoff = (on or today()) - timedelta(days=_grace())
    candidates = set(db.session.execute(select(WorkOrder.asset_id).join(Asset, Asset.id == WorkOrder.asset_id).where(
        WorkOrder.plan_type.in_(CAL_TYPES), WorkOrder.status == "open", WorkOrder.due_date < cutoff,
        Asset.status.in_(HOLDABLE))).scalars())
    candidates |= set(db.session.execute(select(WorkOrder.asset_id).join(Asset, Asset.id == WorkOrder.asset_id).where(
        WorkOrder.plan_type.in_(CAL_TYPES), WorkOrder.status == "done", WorkOrder.certificate_expires_on < cutoff,
        Asset.status.in_(HOLDABLE))).scalars())
    from .hierarchy import ancestors
    for asset_id in list(candidates):  # a component's overdue calibration also holds its parents
        candidates |= {p.id for p in ancestors(db.session.get(Asset, asset_id)) if p.status in HOLDABLE}
    held = 0
    for asset_id in candidates:
        a = db.session.get(Asset, asset_id)
        if a.status in HOLDABLE and is_safety_critical(a) and (reasons := overdue_with_components(a, on)):
            set_status(a, AssetStatus.ON_HOLD, EventType.WORK_ORDER, "Automatic QA hold: " + "; ".join(reasons))
            held += 1
    return held


def hold(asset: Asset, *, user: User, reason: str) -> None:
    if not has_permission(user, P.QA_HOLD):
        raise RuleError("Only a QA engineer can place a hold tag.")
    if asset.status not in (*HOLDABLE, AssetStatus.UNDER_MAINTENANCE.value, AssetStatus.OUT_OF_SERVICE.value):
        raise RuleError(f"An asset that is {asset.status_label.lower()} cannot be put on hold.")
    if len((reason or "").strip()) < 3:
        raise RuleError({"note": "Give the reason for the hold."})
    set_status(asset, AssetStatus.ON_HOLD, EventType.STATUS, f"QA hold by {user.full_name}: {reason.strip()}")


def release(asset: Asset, *, user: User, note: str) -> None:
    from .assets import placement_status
    if not has_permission(user, P.QA_HOLD):
        raise RuleError("Only a QA engineer can release a hold tag.")
    if asset.status != AssetStatus.ON_HOLD.value:
        raise RuleError("This asset is not on hold.")
    if len((note or "").strip()) < 3:
        raise RuleError({"note": "Record why it is safe to release."})
    if why := blocked_reason(asset):
        raise RuleError(why)
    set_status(asset, placement_status(asset.location, asset.department_id), EventType.STATUS,
               f"QA hold released by {user.full_name}: {note.strip()}")


def releasable_holds() -> list[Asset]:
    """Assets on hold whose calibration is now current: QA should review and release them."""
    return [a for a in db.session.execute(select(Asset).where(Asset.status == AssetStatus.ON_HOLD.value)).scalars()
            if not overdue_with_components(a) and not open_investigations(a)]


# ----------------------------------------------------------------------------- reference standards

def check_reference(wo: WorkOrder, *, reference_asset_id, reference_standard, reference_cert_no,
                    reference_cert_expiry: date | None, completed_on: date) -> None:
    ref_text = " ".join((reference_standard or "").split())
    if reference_asset_id:
        ref = db.session.get(Asset, int(reference_asset_id))
        if ref is None:
            raise RuleError("Reference standard not found.")
        if ref.id == wo.asset_id:
            raise RuleError("An instrument cannot be its own reference standard.")
        if ref.status in NOT_USABLE_AS_STANDARD:
            raise RuleError(f"Reference standard {ref.tag} is {ref.status_label.lower()} and cannot be used.")
        if reasons := overdue(ref, completed_on):
            raise RuleError(f"Reference standard {ref.tag} is out of calibration: {'; '.join(reasons)}.")
        last = db.session.execute(select(WorkOrder).where(
            WorkOrder.asset_id == ref.id, WorkOrder.plan_type == PlanType.CALIBRATION.value,
            WorkOrder.status == "done").order_by(WorkOrder.completed_on.desc(), WorkOrder.id.desc())).scalars().first()
        if last is None or last.outcome != "pass":
            raise RuleError(f"Reference standard {ref.tag} has no passing calibration on record.")
        wo.reference_asset_id, wo.reference_standard = ref.id, None
        wo.reference_cert_no, wo.reference_cert_expiry = last.certificate_no, last.certificate_expires_on
    elif ref_text:
        if not (reference_cert_no or "").strip() or reference_cert_expiry is None:
            raise RuleError("Enter the external standard's certificate number and expiry date.")
        if reference_cert_expiry < completed_on:
            raise RuleError("The reference standard's certificate had expired on the day of calibration.")
        wo.reference_asset_id, wo.reference_standard = None, ref_text[:200]
        wo.reference_cert_no, wo.reference_cert_expiry = reference_cert_no.strip()[:100], reference_cert_expiry
    elif wo.plan_type == PlanType.CALIBRATION.value:
        raise RuleError("Name the reference standard used (an in-house instrument, or an external standard "
                        "with its certificate).")


def reference_candidates(exclude_id: int | None = None) -> list[Asset]:
    """In-house instruments that are currently fit to serve as a reference standard."""
    ids = set(db.session.execute(select(WorkOrder.asset_id).where(
        WorkOrder.plan_type == PlanType.CALIBRATION.value, WorkOrder.status == "done",
        WorkOrder.outcome == "pass")).scalars())
    ids.discard(exclude_id)
    out = []
    for a in db.session.execute(select(Asset).where(Asset.id.in_(ids), Asset.status.notin_(NOT_USABLE_AS_STANDARD))
                                .order_by(Asset.tag)).scalars():
        if not overdue(a):
            out.append(a)
    return out


# ----------------------------------------------------------------------------- OOT investigations (FR-5.2)

def open_investigations(asset: Asset) -> list[OotInvestigation]:
    return list(db.session.execute(select(OotInvestigation).where(
        OotInvestigation.asset_id == asset.id, OotInvestigation.status == "open")).scalars())


def last_pass_on(asset: Asset, before: WorkOrder) -> date | None:
    wo = db.session.execute(select(WorkOrder).where(
        WorkOrder.asset_id == asset.id, WorkOrder.plan_type == PlanType.CALIBRATION.value, WorkOrder.status == "done",
        WorkOrder.outcome == "pass", WorkOrder.out_of_tolerance.is_(False), WorkOrder.id != before.id,
        WorkOrder.completed_on <= before.completed_on).order_by(WorkOrder.completed_on.desc(), WorkOrder.id.desc())
        ).scalars().first()
    if wo is not None:
        return wo.completed_on
    return asset.capitalised_on or asset.installation_date or asset.purchase_date


def open_investigation(wo: WorkOrder) -> OotInvestigation:
    asset = wo.asset
    since = last_pass_on(asset, wo)
    bad = [f"{name}: as found {r['found']} (limits {m['min']}–{m['max']} {m['unit']})".rstrip()
           for m in wo.plan.measurements or [] for name, r in [(m["name"], (wo.readings or {}).get(m["name"]))]
           if r and not r["found_ok"]]
    inv = OotInvestigation(number=next_number(OotInvestigation, "OOT"), asset=asset, work_order=wo,
                           detected_on=wo.completed_on, last_pass_on=since, status="open",
                           findings="Out of tolerance as found on " + f"{wo.number}: " + "; ".join(bad))
    db.session.add(inv)
    stmt = select(WorkOrder).where(WorkOrder.reference_asset_id == asset.id, WorkOrder.status == "done",
                                   WorkOrder.id != wo.id)
    if since:
        stmt = stmt.where(WorkOrder.completed_on >= since)
    for done in db.session.execute(stmt.order_by(WorkOrder.completed_on)).scalars():
        inv.impacts.append(OotImpact(kind="calibration", work_order=done, asset=done.asset, reference=done.number,
                                     description=f"{done.asset.tag} {done.asset.name} calibrated with this standard on "
                                                 f"{done.completed_on:%d-%m-%Y} (certificate {done.certificate_no or '—'})"))
    where = asset.department.name if asset.department else (asset.location.name if asset.location else "service")
    inv.impacts.append(OotImpact(kind="usage", asset=asset, reference=asset.tag,
                                 description=f"Used in {where} from {since:%d-%m-%Y} to {wo.completed_on:%d-%m-%Y}: "
                                             "review measurements, procedures and results relying on it"
                                 if since else f"Used in {where} up to {wo.completed_on:%d-%m-%Y} (no earlier "
                                               "passing calibration on record)"))
    db.session.flush()
    event(asset, EventType.WORK_ORDER, note=f"{inv.number} opened: out of tolerance as found ({wo.number})")
    return inv


def _require_qa(user: User) -> None:
    if not has_permission(user, P.QA_HOLD):
        raise RuleError("Only a QA engineer can work on out-of-tolerance investigations.")


def add_impact(inv: OotInvestigation, *, user: User, kind: str, reference: str, description: str) -> OotImpact:
    _require_qa(user)
    if inv.status != "open":
        raise RuleError("This investigation is closed.")
    if kind not in ("procedure", "batch", "other"):
        raise RuleError({"kind": "choose procedure, lot / batch or other"})
    description = " ".join((description or "").split())
    if len(description) < 5:
        raise RuleError({"description": "Describe what may be affected."})
    imp = OotImpact(kind=kind, reference=" ".join((reference or "").split())[:100] or None, description=description)
    inv.impacts.append(imp)
    db.session.flush()
    return imp


def decide(imp: OotImpact, *, user: User, decision: str, note: str = "") -> None:
    _require_qa(user)
    if imp.investigation.status != "open":
        raise RuleError("This investigation is closed.")
    if decision not in OOT_DECISIONS or decision == "pending":
        raise RuleError("Choose a decision.")
    note = (note or "").strip()
    if decision != "no_impact" and len(note) < 3:
        raise RuleError({"note": "Record what will be done and why."})
    imp.decision, imp.note, imp.decided_by_id, imp.decided_at = decision, note or None, user.id, utcnow()
    if decision == "repeat" and imp.work_order is not None:
        pull_forward(imp.work_order, reason=f"{imp.investigation.number}: reference standard was out of tolerance")


def pull_forward(done: WorkOrder, *, reason: str) -> WorkOrder:
    """Bring the impacted asset's next calibration forward to today."""
    from .pm import generate
    open_wo = db.session.execute(select(WorkOrder).where(
        WorkOrder.plan_id == done.plan_id, WorkOrder.asset_id == done.asset_id, WorkOrder.status == "open")).scalars().first()
    if open_wo is None:
        open_wo = WorkOrder(number=next_number(WorkOrder, "WO"), plan_id=done.plan_id, asset_id=done.asset_id,
                            plan_type=done.plan_type, due_date=today(), status="open")
        db.session.add(open_wo)
    open_wo.due_date = min(open_wo.due_date, today())
    open_wo.notes = ((open_wo.notes + "\n") if open_wo.notes else "") + f"Re-test: {reason}"
    db.session.flush()
    event(done.asset, EventType.WORK_ORDER, note=f"{open_wo.number} brought forward to today — {reason}")
    generate()
    return open_wo


def close(inv: OotInvestigation, *, user: User, conclusion: str, incident_id=None) -> None:
    _require_qa(user)
    if inv.status != "open":
        raise RuleError("This investigation is already closed.")
    if inv.pending:
        raise RuleError(f"Decide every item first ({inv.pending} still pending).")
    conclusion = (conclusion or "").strip()
    if len(conclusion) < 10:
        raise RuleError({"conclusion": "Write the conclusion (at least 10 characters)."})
    if incident_id not in (None, ""):
        from ..models import Incident
        if not str(incident_id).isdigit() or db.session.get(Incident, int(incident_id)) is None:
            raise RuleError({"incident_id": "choose an incident / CAPA record"})
        inv.incident_id = int(incident_id)
    inv.status, inv.conclusion, inv.closed_by_id, inv.closed_at = "closed", conclusion, user.id, utcnow()
    event(inv.asset, EventType.WORK_ORDER, note=f"{inv.number} closed: {conclusion[:150]}")


# ----------------------------------------------------------------------------- register

def register(*, asset_filter=None, on: date | None = None) -> list[dict]:
    """One row per asset and calibration / safety plan: last result, certificate, next due, state."""
    on = on or today()
    stmt = select(WorkOrder).where(WorkOrder.plan_type.in_(CAL_TYPES), WorkOrder.status.in_(["open", "done"]))
    if asset_filter is not None:
        stmt = stmt.where(WorkOrder.asset_id.in_(asset_filter))
    rows: dict[tuple, dict] = {}
    for wo in db.session.execute(stmt.order_by(WorkOrder.id)).scalars():
        r = rows.setdefault((wo.plan_id, wo.asset_id), {"asset": wo.asset, "plan": wo.plan, "last": None, "open": None})
        if wo.status == "done" and (r["last"] is None or (wo.completed_on, wo.id) > (r["last"].completed_on, r["last"].id)):
            r["last"] = wo
        elif wo.status == "open":
            r["open"] = wo
    cutoff = on - timedelta(days=_grace())
    out = []
    for r in rows.values():
        last, nxt = r["last"], r["open"]
        due = nxt.due_date if nxt else (last.next_due if last else None)
        expiry = last.certificate_expires_on if last else None
        if (due and due < cutoff) or (expiry and expiry < cutoff):
            state = "overdue"
        elif last is not None and last.outcome == "fail":
            state = "failed"
        elif due and due <= on + timedelta(days=30):
            state = "due_soon"
        else:
            state = "ok"
        r.update(due=due, expiry=expiry, state=state, safety_critical=is_safety_critical(r["asset"]))
        out.append(r)
    order = {"overdue": 0, "failed": 1, "due_soon": 2, "ok": 3}
    return sorted(out, key=lambda r: (order[r["state"]], r["due"] or date.max, r["asset"].tag))


def overdue_percent(rows: list[dict]) -> float | None:
    """FRS KPI: Calibration overdue %."""
    return round(100 * sum(r["state"] == "overdue" for r in rows) / len(rows), 1) if rows else None


STATE_LABELS = {"overdue": "Overdue", "failed": "Failed", "due_soon": "Due within 30 days", "ok": "In calibration"}
IMPACT_KINDS = OOT_IMPACT_KINDS
