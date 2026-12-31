"""FR-12 breakdown tickets: Open -> Assigned -> In progress -> (Waiting) -> Resolved -> Closed.
The reporter confirms closure. An asset is Under maintenance while any ticket is active."""
from __future__ import annotations

from sqlalchemy import select

from ..extensions import db
from ..models import Asset, AssetStatus, EventType, Priority, Role, Ticket, TicketStatus, User
from ..models.mixins import utcnow
from . import assets as asset_svc
from .common import RuleError, ensure_serviceable, event, next_number, set_status

ACTIVE = [s.value for s in TicketStatus if s.active]


def sync_asset_status(asset: Asset) -> None:
    active = db.session.execute(select(Ticket.id).where(Ticket.asset_id == asset.id, Ticket.status.in_(ACTIVE))
                                .limit(1)).first() is not None
    if active and asset.status in (AssetStatus.IN_STORE.value, AssetStatus.IN_USE.value):
        set_status(asset, AssetStatus.UNDER_MAINTENANCE, EventType.TICKET, "Breakdown ticket open")
    elif not active and asset.status == AssetStatus.UNDER_MAINTENANCE.value:
        set_status(asset, asset_svc.placement_status(asset.location, asset.department_id), EventType.TICKET,
                   "All tickets resolved")


def create(asset: Asset, *, problem: str, priority: str, user_id: int | None, source: str = "manual",
           work_order_id=None, incident_id=None) -> Ticket:
    ensure_serviceable(asset)
    problem = (problem or "").strip()
    if len(problem) < 5:
        raise RuleError("Describe the problem (at least 5 characters).")
    if priority not in {p.value for p in Priority}:
        raise RuleError("Choose a priority.")
    if asset_svc.contains_secret(problem):
        raise RuleError("Passwords and recovery keys must not be recorded.")
    t = Ticket(number=next_number(Ticket, "TKT"), asset=asset, problem=problem, priority=priority,
               reported_by_id=user_id, source=source, opened_at=utcnow(), status=TicketStatus.OPEN.value, work_order_id=work_order_id,
               incident_id=incident_id)
    db.session.add(t)
    db.session.flush()
    event(asset, EventType.TICKET, note=f"{t.number} raised: {problem[:150]}")
    sync_asset_status(asset)
    return t


def engineers_for(asset: Asset) -> list[User]:
    role = Role.IT if asset.category and asset.category.asset_class == "it" else Role.BIOMED
    return list(db.session.execute(select(User).where(User.active.is_(True), User.role == role.value)
                                   .order_by(User.full_name)).scalars())


def assign(t: Ticket, *, engineer_id: int | None, vendor: str | None) -> None:
    _require_active(t)
    if not engineer_id and not (vendor or "").strip():
        raise RuleError("Choose an engineer or enter the vendor.")
    if engineer_id:
        eng = db.session.get(User, engineer_id)
        if eng is None or not eng.active or eng.role not in (Role.BIOMED.value, Role.IT.value, Role.ADMIN.value):
            raise RuleError("Choose an active engineer.")
    t.assigned_to_id = engineer_id or None
    t.vendor = (vendor or "").strip() or None
    t.assigned_at = t.assigned_at or utcnow()
    if t.status == TicketStatus.OPEN.value:
        t.status = TicketStatus.ASSIGNED.value


def start(t: Ticket) -> None:
    _require_active(t)
    t.started_at = t.started_at or utcnow()
    t.assigned_at = t.assigned_at or t.started_at
    t.status = TicketStatus.IN_PROGRESS.value


def wait(t: Ticket, note: str) -> None:
    _require_active(t)
    t.status = TicketStatus.WAITING.value
    t.waiting_since = utcnow()
    t.work_done = _append(t.work_done, f"Waiting: {note}")


def resolve(t: Ticket, *, work_done: str, parts: str | None, cost) -> None:
    _require_active(t)
    if len((work_done or "").strip()) < 3:
        raise RuleError("Record the work done.")
    t.started_at = t.started_at or utcnow()
    t.assigned_at = t.assigned_at or t.started_at
    t.resolved_at = utcnow()
    t.work_done = _append(t.work_done, work_done.strip())
    t.parts = (parts or "").strip() or t.parts
    t.cost = asset_svc.parse_decimal(cost) if cost not in (None, "") else t.cost
    t.status = TicketStatus.RESOLVED.value
    from .stock import release_for
    release_for(ticket=t)  # unused reserved spares go back to free stock
    event(t.asset, EventType.TICKET, note=f"{t.number} resolved: {work_done.strip()[:150]}")
    sync_asset_status(t.asset)


def confirm(t: Ticket, *, user, satisfied: bool, note: str = "") -> None:
    """The reporter confirms closure (or someone who manages tickets, if nobody reported it)."""
    if t.status != TicketStatus.RESOLVED.value:
        raise RuleError("Only a resolved ticket can be confirmed.")
    if t.reported_by_id and t.reported_by_id != user.id and user.role != Role.ADMIN.value:
        raise RuleError("Only the person who reported the fault can confirm closure.")
    if satisfied:
        t.status = TicketStatus.CLOSED.value
        t.closed_at = utcnow()
        t.reporter_confirmed = True
    else:
        t.status = TicketStatus.IN_PROGRESS.value
        t.resolved_at = None
        t.work_done = _append(t.work_done, f"Re-opened by reporter: {note}")
        sync_asset_status(t.asset)


def _require_active(t: Ticket):
    if not t.status_enum.active:
        raise RuleError("This ticket is already resolved or closed.")


def _append(old: str | None, line: str) -> str:
    from ..utils import now_local
    stamp = now_local().strftime("%d-%m-%Y %H:%M")
    return ((old + "\n") if old else "") + f"[{stamp}] {line}"


def fmt_minutes(m: int | None) -> str:
    if m is None:
        return ""
    d, rem = divmod(m, 1440)
    h, mi = divmod(rem, 60)
    return (f"{d}d " if d else "") + f"{h}h {mi:02d}m"
