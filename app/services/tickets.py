"""Breakdown / corrective work orders (PRD FR-12, EAMS FRS FR-4.3, 4.5, 7.1, 7.3).

Lifecycle (FR-7.1), each step gated by role:

    Requested --approve--> Approved --assign--> Assigned --start--> In progress
        <--> Pending parts / vendor --complete--> Completed --QA--> QA verified --close--> Closed

* Approval: a supervisor (planner), the department in-charge or Admin. Requests raised by an
  approver, or by the system (failed PM, recall), are approved on creation. A Critical fault
  is an emergency: work may start before approval, but it must be approved before closing.
* Assignment honours the skill matrix: an engineer must hold every skill the asset's
  category requires.
* Completion records the technician's sign-off. QA verification (by a QA engineer, not the
  technician) is required per the "qa_verification" setting. The custodian (reporter or
  department in-charge) confirms the fix; a supervisor closes the job with their sign-off.
* An asset is Under maintenance while any of its work orders is active.
"""
from __future__ import annotations

from sqlalchemy import select

from ..extensions import db
from ..models import (Asset, AssetStatus, Category, EventType, FailureCode, Priority, Role, Signoff, Ticket,
                      TicketStatus, User)
from ..models.mixins import utcnow
from ..security import P, has_permission
from . import assets as asset_svc
from . import audit, settings, sla
from .common import RuleError, ensure_serviceable, event, next_number, parse_minutes, set_status

ACTIVE = [s.value for s in TicketStatus if s.active]
S = TicketStatus
FISHBONE = {"people": "People", "machine": "Equipment", "method": "Method / procedure", "material": "Material / spares",
            "measurement": "Measurement", "environment": "Environment"}


def sync_asset_status(asset: Asset) -> None:
    active = db.session.execute(select(Ticket.id).where(Ticket.asset_id == asset.id, Ticket.status.in_(ACTIVE))
                                .limit(1)).first() is not None
    if active and asset.status in (AssetStatus.IN_STORE.value, AssetStatus.IN_USE.value, AssetStatus.IDLE.value):
        set_status(asset, AssetStatus.UNDER_MAINTENANCE, EventType.TICKET, "Breakdown ticket open")
    elif not active and asset.status == AssetStatus.UNDER_MAINTENANCE.value:
        from .calibration import blocked_reason
        if why := blocked_reason(asset):
            set_status(asset, AssetStatus.ON_HOLD, EventType.TICKET, "All tickets resolved; on QA hold. " + why)
        else:
            set_status(asset, asset_svc.placement_status(asset.location, asset.department_id), EventType.TICKET,
                       "All tickets resolved")


def _code(code_id, kind: str, field: str) -> int | None:
    if code_id in (None, ""):
        return None
    c = db.session.get(FailureCode, int(code_id)) if str(code_id).isdigit() else None
    if c is None or c.kind != kind or not c.active:
        raise RuleError({field: "choose a code from the list"})
    return c.id


def _sign(t: Ticket, role: str, user_id: int | None, statement: str) -> Signoff:
    if user_id is None:
        raise RuleError("A signed-in person must sign this step.")
    _, _, ip = audit.actor()
    s = Signoff(entity_type="ticket", entity_id=t.id, role=role, user_id=user_id, statement=statement, ip=ip,
                signed_at=utcnow())
    db.session.add(s)
    return s


def signoffs(t: Ticket) -> list[Signoff]:
    return list(db.session.execute(select(Signoff).where(Signoff.entity_type == "ticket", Signoff.entity_id == t.id)
                                   .order_by(Signoff.id)).scalars())


def _signer(t: Ticket, role: str) -> int | None:
    rows = [s for s in signoffs(t) if s.role == role]
    return rows[-1].user_id if rows else None


def create(asset: Asset, *, problem: str, priority: str, user_id: int | None, source: str = "manual",
           work_order_id=None, incident_id=None, symptom_id=None) -> Ticket:
    ensure_serviceable(asset)
    problem = (problem or "").strip()
    if len(problem) < 5:
        raise RuleError("Describe the problem (at least 5 characters).")
    if priority not in {p.value for p in Priority}:
        raise RuleError("Choose a priority.")
    if asset_svc.contains_secret(problem):
        raise RuleError("Passwords and recovery keys must not be recorded.")
    t = Ticket(number=next_number(Ticket, "TKT"), asset=asset, problem=problem, priority=priority,
               reported_by_id=user_id, source=source, opened_at=utcnow(), status=S.OPEN.value,
               work_order_id=work_order_id, incident_id=incident_id,
               symptom_id=_code(symptom_id, "symptom", "symptom_id"), paused_minutes=0, escalation_level=0)
    db.session.add(t)
    sla.apply(t)
    reporter = db.session.get(User, user_id) if user_id else None
    if source in ("pm_fail", "recall") or (reporter is not None and has_permission(reporter, P.TICKET_APPROVE)):
        t.status = S.APPROVED.value
        t.approved_at = t.opened_at
        t.approved_by_id = user_id
    db.session.flush()
    event(asset, EventType.TICKET, note=f"{t.number} raised: {problem[:150]}")
    sync_asset_status(asset)
    return t


# ----------------------------------------------------------------------------- approval

def approve(t: Ticket, *, user: User, note: str | None = None) -> None:
    if not has_permission(user, P.TICKET_APPROVE):
        raise RuleError("Only a supervisor or the department in-charge can approve.")
    if t.approved_at is not None:
        raise RuleError("This request is already approved.")
    if not t.status_enum.active:
        raise RuleError("This work order is no longer active.")
    t.approved_at, t.approved_by_id = utcnow(), user.id
    if t.status == S.OPEN.value:
        t.status = S.APPROVED.value
    t.work_done = _append(t.work_done, f"Approved by {user.full_name}" + (f": {note.strip()}" if note and note.strip() else ""))


def reject(t: Ticket, *, user: User, note: str) -> None:
    if not has_permission(user, P.TICKET_APPROVE):
        raise RuleError("Only a supervisor or the department in-charge can reject a request.")
    if t.status != S.OPEN.value:
        raise RuleError("Only a request that is not yet approved can be rejected.")
    if len((note or "").strip()) < 3:
        raise RuleError("Give a reason for rejecting the request.")
    t.status, t.closed_at, t.closed_by_id = S.CLOSED.value, utcnow(), user.id
    t.work_done = _append(t.work_done, f"Request rejected by {user.full_name}: {note.strip()}")
    sync_asset_status(t.asset)


# ----------------------------------------------------------------------------- assignment and work

def engineers_for(asset: Asset) -> list[User]:
    role = Role.IT if asset.category and asset.category.asset_class == "it" else Role.BIOMED
    return list(db.session.execute(select(User).where(User.active.is_(True), User.role == role.value)
                                   .order_by(User.full_name)).scalars())


def required_skills(asset: Asset) -> set[str]:
    out: set[str] = set()
    for c in (asset.category, asset.sub_category):
        if c is not None:
            out |= set(c.required_skills or [])
            if c.parent_id:
                parent = db.session.get(Category, c.parent_id)
                out |= set(parent.required_skills or []) if parent else set()
    return {s.strip() for s in out if s and s.strip()}


def missing_skills(user: User, asset: Asset) -> list[str]:
    held = {s.strip().lower() for s in (user.skills or [])}
    return sorted(s for s in required_skills(asset) if s.lower() not in held)


def _require_go_ahead(t: Ticket) -> None:
    if t.approved_at is None and not t.is_emergency:
        raise RuleError("This request must be approved first. Only Critical (emergency) faults may start before approval.")


def assign(t: Ticket, *, engineer_id: int | None, vendor: str | None) -> None:
    _require_active(t)
    _require_go_ahead(t)
    if not engineer_id and not (vendor or "").strip():
        raise RuleError("Choose an engineer or enter the vendor.")
    if engineer_id:
        eng = db.session.get(User, engineer_id)
        if eng is None or not eng.active or eng.role not in (Role.BIOMED.value, Role.IT.value, Role.ADMIN.value):
            raise RuleError("Choose an active engineer.")
        gaps = missing_skills(eng, t.asset)
        if gaps:
            raise RuleError(f"{eng.full_name} does not hold the skill(s) this equipment needs: {', '.join(gaps)}.")
    t.assigned_to_id = engineer_id or None
    t.vendor = (vendor or "").strip() or None
    t.assigned_at = t.assigned_at or utcnow()
    if t.status in (S.OPEN.value, S.APPROVED.value):
        t.status = S.ASSIGNED.value


def start(t: Ticket) -> None:
    _require_active(t)
    _require_go_ahead(t)
    if not t.assigned_to_id and not t.vendor:
        raise RuleError("Assign an engineer or vendor before starting work.")
    if t.status == S.WAITING.value:
        sla.resume(t)
    t.started_at = t.started_at or utcnow()
    t.assigned_at = t.assigned_at or t.started_at
    t.status = S.IN_PROGRESS.value


def wait(t: Ticket, note: str) -> None:
    _require_active(t)
    if t.status not in (S.IN_PROGRESS.value, S.ASSIGNED.value):
        raise RuleError("Only work that has been assigned or started can wait for parts or a vendor.")
    t.status = S.WAITING.value
    sla.pause(t)
    t.work_done = _append(t.work_done, f"Pending parts / vendor: {note}")


def qa_required(t: Ticket) -> bool:
    mode = (settings.get("qa_verification") or "high").strip().lower()
    if mode == "all":
        return True
    if mode == "none":
        return False
    return t.is_emergency or (t.asset is not None and t.asset.criticality == "High")


def resolve(t: Ticket, *, work_done: str, parts: str | None, cost, user_id: int | None = None,
            failure_mode_id=None, cause_id=None, remedy_id=None, labour_minutes=None) -> None:
    """Complete the work (technician sign-off)."""
    _require_active(t)
    _require_go_ahead(t)
    if len((work_done or "").strip()) < 3:
        raise RuleError("Record the work done.")
    t.failure_mode_id = _code(failure_mode_id, "failure_mode", "failure_mode_id") or t.failure_mode_id
    t.cause_id = _code(cause_id, "cause", "cause_id") or t.cause_id
    t.remedy_id = _code(remedy_id, "remedy", "remedy_id") or t.remedy_id
    if qa_required(t) and t.failure_mode_id is None and _codes_exist("failure_mode"):
        raise RuleError("Record the failure mode: this work order needs QA verification.")
    if t.status == S.WAITING.value:
        sla.resume(t)
    t.started_at = t.started_at or utcnow()
    t.assigned_at = t.assigned_at or t.started_at
    t.resolved_at = utcnow()
    t.work_done = _append(t.work_done, work_done.strip())
    t.parts = (parts or "").strip() or t.parts
    t.cost = asset_svc.parse_decimal(cost) if cost not in (None, "") else t.cost
    t.labour_minutes = parse_minutes(labour_minutes) if labour_minutes not in (None, "") else t.labour_minutes
    t.status = S.RESOLVED.value
    signer = user_id or audit.actor()[0] or t.assigned_to_id
    _sign(t, "technician", signer, "I completed this work and the equipment was tested and working.")
    from .stock import release_for
    release_for(ticket=t)  # unused reserved spares go back to free stock
    event(t.asset, EventType.TICKET, note=f"{t.number} completed: {work_done.strip()[:150]}")
    sync_asset_status(t.asset)


def _codes_exist(kind: str) -> bool:
    return db.session.execute(select(FailureCode.id).where(FailureCode.kind == kind, FailureCode.active.is_(True))
                              .limit(1)).first() is not None


def qa_verify(t: Ticket, *, user: User, passed: bool, note: str = "") -> None:
    if not has_permission(user, P.QA_VERIFY):
        raise RuleError("Only a QA engineer can verify work.")
    if t.status != S.RESOLVED.value:
        raise RuleError("Only completed work can be QA verified.")
    if _signer(t, "technician") == user.id:
        raise RuleError("The technician who did the work cannot also QA-verify it.")
    if passed:
        t.status, t.qa_at, t.qa_by_id = S.QA_VERIFIED.value, utcnow(), user.id
        _sign(t, "qa", user.id, "I verified the work against the checklist and the equipment is safe to use."
              + (f" {note.strip()}" if note and note.strip() else ""))
    else:
        if len((note or "").strip()) < 3:
            raise RuleError("Say what failed QA.")
        _reopen(t, f"QA rejected by {user.full_name}: {note.strip()}")


def _reopen(t: Ticket, line: str) -> None:
    t.status = S.IN_PROGRESS.value
    t.resolved_at = None
    t.qa_at = t.qa_by_id = None
    t.reporter_confirmed = False
    t.work_done = _append(t.work_done, line)
    sync_asset_status(t.asset)


def _is_custodian(t: Ticket, user: User) -> bool:
    if user.role == Role.ADMIN.value:
        return True
    if t.reported_by_id:
        return user.id == t.reported_by_id or (user.role == Role.INCHARGE.value and
                                               t.asset.department_id in user.department_ids)
    return has_permission(user, P.TICKET_APPROVE)


def closable(t: Ticket) -> tuple[bool, str]:
    if t.status == S.RESOLVED.value and qa_required(t):
        return False, "QA verification is needed before closing."
    if t.status not in (S.RESOLVED.value, S.QA_VERIFIED.value):
        return False, "Only completed work can be closed."
    return True, ""


def confirm(t: Ticket, *, user, satisfied: bool, note: str = "") -> None:
    """The custodian (the reporter, their department in-charge, or Admin) confirms the fix.
    If the custodian is also a supervisor, the job closes at the same time."""
    if t.status not in (S.RESOLVED.value, S.QA_VERIFIED.value):
        raise RuleError("Only completed work can be confirmed.")
    if not _is_custodian(t, user):
        raise RuleError("Only the person who reported the fault (or their department in-charge) can confirm.")
    if not satisfied:
        _reopen(t, f"Re-opened by {user.full_name}: {note}")
        return
    if t.reporter_confirmed:
        raise RuleError("The fix has already been confirmed.")
    t.reporter_confirmed = True
    _sign(t, "custodian", user.id, "The equipment is back in use and working to my satisfaction.")
    ok, _ = closable(t)
    if ok and has_permission(user, P.TICKET_APPROVE) and _signer(t, "technician") != user.id:
        close(t, user=user)


def close(t: Ticket, *, user: User, note: str | None = None) -> None:
    """Supervisor sign-off and closure."""
    if not has_permission(user, P.TICKET_APPROVE):
        raise RuleError("Only a supervisor or the department in-charge can close a work order.")
    ok, why = closable(t)
    if not ok:
        raise RuleError(why)
    if _signer(t, "technician") == user.id:
        raise RuleError("The technician who did the work cannot also close it as supervisor.")
    note = (note or "").strip()
    if t.reported_by_id and not t.reporter_confirmed and len(note) < 5:
        raise RuleError("The reporter has not confirmed the fix. Give the reason for closing without confirmation.")
    if t.approved_at is None:  # emergency work approved retrospectively
        t.approved_at, t.approved_by_id = utcnow(), user.id
        t.work_done = _append(t.work_done, f"Emergency work approved retrospectively by {user.full_name}")
    if note:
        t.work_done = _append(t.work_done, f"Closed by {user.full_name}: {note}")
    t.status, t.closed_at, t.closed_by_id = S.CLOSED.value, utcnow(), user.id
    _sign(t, "supervisor", user.id, "I reviewed this work order and approve its closure.")


# ----------------------------------------------------------------------------- RCA (FR-4.5)

def save_rca(t: Ticket, *, failure_mode_id=None, cause_id=None, remedy_id=None, five_whys: list[str] | None = None,
             fishbone: dict[str, str] | None = None, capa_reference: str | None = None, incident_id=None) -> None:
    if t.status == S.CLOSED.value:
        raise RuleError("A closed work order cannot be changed.")
    t.failure_mode_id = _code(failure_mode_id, "failure_mode", "failure_mode_id")
    t.cause_id = _code(cause_id, "cause", "cause_id")
    t.remedy_id = _code(remedy_id, "remedy", "remedy_id")
    whys = [" ".join((w or "").split())[:300] for w in (five_whys or [])][:5]
    t.five_whys = whys if any(whys) else None
    bone = {k: " ".join((fishbone or {}).get(k, "").split())[:300] for k in FISHBONE}
    t.fishbone = bone if any(bone.values()) else None
    t.capa_reference = " ".join((capa_reference or "").split())[:100] or None
    if incident_id not in (None, ""):
        from ..models import Incident
        inc = db.session.get(Incident, int(incident_id)) if str(incident_id).isdigit() else None
        if inc is None:
            raise RuleError({"incident_id": "choose an incident / CAPA record"})
        t.incident_id = inc.id
    for v in [*(t.five_whys or []), *((t.fishbone or {}).values()), t.capa_reference]:
        if asset_svc.contains_secret(v):
            raise RuleError("Passwords and recovery keys must not be recorded.")


# ----------------------------------------------------------------------------- helpers

def _require_active(t: Ticket):
    if not t.status_enum.active:
        raise RuleError("This work order is already completed or closed.")


def _append(old: str | None, line: str) -> str:
    from ..utils import now_local
    stamp = now_local().strftime("%d-%m-%Y %H:%M")
    return ((old + "\n") if old else "") + f"[{stamp}] {line}"


def fmt_minutes(m: int | None) -> str:
    if m is None:
        return ""
    neg = m < 0
    m = abs(m)
    d, rem = divmod(m, 1440)
    h, mi = divmod(rem, 60)
    return ("-" if neg else "") + (f"{d}d " if d else "") + f"{h}h {mi:02d}m"
