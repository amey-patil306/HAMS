"""EAMS FRS FR-4.4: SLA timers and the escalation engine.

* When a fault is raised its tier is fixed: the asset's criticality, or High for a
  Critical-priority fault. Response and resolution deadlines come from the SLA matrix
  (Settings). Time spent Pending parts / vendor is added to the resolution deadline.
* Response = an engineer has started work. Resolution = the work is completed.
* The sweep (CLI every few minutes, and from page views at most every 5 minutes):
    level 1, response breached:
        - not yet approved          -> escalate to approvers (alert)
        - approved, nobody assigned -> auto-assign the least-loaded qualified engineer
        - assigned, not started     -> reassign to another qualified engineer, if any
    level 2, resolution breached    -> manager escalation (alert to supervisors / in-charge)
    level 3, twice the resolution time overdue -> escalation to the System Admin (alert)
  Every escalation is written to the work log and the audit trail.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select

from ..extensions import db
from ..models import Setting, Ticket, TicketStatus, User
from ..models.mixins import utcnow
from . import audit, settings

DEFAULT_MATRIX = {"High": (30, 480), "Medium": (120, 1440), "Low": (480, 4320)}
ACTIVE = [s.value for s in TicketStatus if s.active]


def matrix() -> dict[str, tuple[int, int]]:
    out = dict(DEFAULT_MATRIX)
    for line in (settings.get("sla_matrix") or "").splitlines():
        if ":" not in line:
            continue
        tier, _, rest = line.partition(":")
        parts = [p.strip() for p in rest.split(",")]
        try:
            resp, resol = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            continue
        if resp > 0 and resol > 0:
            out[tier.strip().capitalize()] = (resp, resol)
    return out


def tier_for(t: Ticket) -> str:
    if t.priority == "critical":
        return "High"
    return (t.asset.criticality if t.asset and t.asset.criticality else "Medium")


def apply(t: Ticket) -> None:
    t.sla_tier = tier_for(t)
    resp, resol = matrix().get(t.sla_tier, DEFAULT_MATRIX["Medium"])
    start = t.opened_at or utcnow()
    t.response_due_at = start + timedelta(minutes=resp)
    t.resolve_due_at = start + timedelta(minutes=resol)


def pause(t: Ticket) -> None:
    if t.waiting_since is None:
        t.waiting_since = utcnow()


def resume(t: Ticket) -> None:
    """Leaving Pending parts / vendor: the waiting time extends the resolution deadline."""
    if t.waiting_since is None:
        return
    mins = int((utcnow() - t.waiting_since).total_seconds() // 60)
    t.paused_minutes = (t.paused_minutes or 0) + mins
    if t.resolve_due_at is not None:
        t.resolve_due_at = t.resolve_due_at + timedelta(minutes=mins)
    t.waiting_since = None


def effective_resolve_due(t: Ticket, now: datetime | None = None) -> datetime | None:
    if t.resolve_due_at is None:
        return None
    if t.status == TicketStatus.WAITING.value and t.waiting_since:
        return t.resolve_due_at + ((now or utcnow()) - t.waiting_since)
    return t.resolve_due_at


@dataclass
class Clock:
    state: str              # met / breached / running / at_risk / paused / none
    due: datetime | None
    minutes_left: int | None


def _clock(done_at, due, now, paused=False) -> Clock:
    if due is None:
        return Clock("none", None, None)
    if done_at is not None:
        return Clock("met" if done_at <= due else "breached", due, None)
    left = int((due - now).total_seconds() // 60)
    if left < 0:
        return Clock("breached", due, left)
    if paused:
        return Clock("paused", due, left)
    return Clock("at_risk" if left <= 30 else "running", due, left)


def response_clock(t: Ticket, now: datetime | None = None) -> Clock:
    now = now or utcnow()
    return _clock(t.started_at, t.response_due_at, now)


def resolution_clock(t: Ticket, now: datetime | None = None) -> Clock:
    now = now or utcnow()
    return _clock(t.resolved_at, effective_resolve_due(t, now), now, paused=t.status == TicketStatus.WAITING.value)


# ----------------------------------------------------------------------------- escalation

def qualified_engineers(t: Ticket, exclude_id: int | None = None) -> list[User]:
    from .tickets import engineers_for, missing_skills
    return [e for e in engineers_for(t.asset) if e.id != exclude_id and not missing_skills(e, t.asset)]


def least_loaded(engineers: list[User]) -> User | None:
    if not engineers:
        return None
    load = dict(db.session.execute(select(Ticket.assigned_to_id, func.count()).where(
        Ticket.status.in_(ACTIVE), Ticket.assigned_to_id.in_([e.id for e in engineers]))
        .group_by(Ticket.assigned_to_id)).all())
    return min(engineers, key=lambda e: (load.get(e.id, 0), e.full_name))


def _log(t: Ticket, text: str) -> None:
    from .tickets import _append
    t.work_done = _append(t.work_done, f"SLA: {text}")
    audit.log("ticket.escalated", entity=t, summary=text, context={"level": t.escalation_level})


def sweep(now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    counts = {"assigned": 0, "reassigned": 0, "escalated": 0}
    with audit.system_actor("sla-engine"):
        for t in db.session.execute(select(Ticket).where(Ticket.status.in_(ACTIVE),
                                                         Ticket.response_due_at.isnot(None))).scalars():
            if t.escalation_level < 1 and t.started_at is None and now > t.response_due_at:
                t.escalation_level, t.escalated_at = 1, now
                counts["escalated"] += 1
                if t.status == TicketStatus.OPEN.value and not t.is_emergency:
                    _log(t, "response time passed while waiting for approval; approvers alerted")
                elif t.assigned_to_id is None and not t.vendor:
                    eng = least_loaded(qualified_engineers(t))
                    if eng is not None:
                        t.assigned_to_id, t.assigned_at = eng.id, t.assigned_at or now
                        if t.status in (TicketStatus.OPEN.value, TicketStatus.APPROVED.value):
                            t.status = TicketStatus.ASSIGNED.value
                        counts["assigned"] += 1
                        _log(t, f"response time passed; auto-assigned to {eng.full_name}")
                    else:
                        _log(t, "response time passed; no qualified engineer available — supervisors alerted")
                elif t.assigned_to_id is not None:
                    eng = least_loaded(qualified_engineers(t, exclude_id=t.assigned_to_id))
                    if eng is not None:
                        old = t.assigned_to.full_name if t.assigned_to else "previous engineer"
                        t.assigned_to_id, t.assigned_at = eng.id, now
                        counts["reassigned"] += 1
                        _log(t, f"not started within response time; reassigned from {old} to {eng.full_name}")
                    else:
                        _log(t, "not started within response time; supervisors alerted")
                else:
                    _log(t, "vendor has not responded within response time; supervisors alerted")
            due = effective_resolve_due(t, now)
            if due is None or now <= due:
                continue
            resol_minutes = matrix().get(t.sla_tier or "Medium", DEFAULT_MATRIX["Medium"])[1]
            if t.escalation_level < 2:
                t.escalation_level, t.escalated_at = 2, now
                counts["escalated"] += 1
                _log(t, "resolution time passed; escalated to supervisors / department in-charge")
            if t.escalation_level < 3 and now > due + timedelta(minutes=resol_minutes):
                t.escalation_level, t.escalated_at = 3, now
                counts["escalated"] += 1
                _log(t, "twice the resolution time passed; escalated to the System Admin")
    return counts


def maybe_sweep(min_interval_s: int = 300) -> None:
    row = db.session.get(Setting, "sla_last_sweep")
    now = time.time()
    if row is not None and row.value and now - float(row.value) < min_interval_s:
        return
    sweep()
    if row is None:
        db.session.add(Setting(key="sla_last_sweep", value=str(now)))
    else:
        row.value = str(now)
    db.session.commit()
