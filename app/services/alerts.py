"""FR-19 alert centre. Alerts are computed live from the register (no stale copies) and
limited to what the user may see. Acknowledging hides an alert for that user; the key
includes the due date, so the next cycle alerts again. Overdue items on High-criticality
assets escalate to the department head after the configured number of days."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from flask import url_for
from sqlalchemy import select

from ..extensions import db
from ..models import (AlertAck, Asset, AssetStatus, Contract, Disposal, DisposalStatus, Incident, Role, Ticket,
                      Transfer, TransferStatus, WorkOrder)
from ..security import P, can, scope_assets
from . import settings
from .common import today
from .control import can_decide, contract_visit_status, overdue_loans
from .tickets import ACTIVE

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


@dataclass
class Alert:
    key: str
    kind: str
    severity: str
    title: str
    detail: str
    url: str
    due: date | None = None
    department: str | None = None
    escalated: bool = False


def _escalation_days() -> int:
    try:
        return int(settings.get("escalation_days") or 7)
    except ValueError:
        return 7


def compute(user) -> list[Alert]:
    t = today()
    visible = scope_assets(select(Asset.id), user).scalar_subquery()
    out: list[Alert] = []
    esc_days = _escalation_days()

    def dept(a):
        return a.department.name if a.department else None

    # Warranty ending within 60 days
    for a in db.session.execute(select(Asset).where(Asset.id.in_(visible), Asset.warranty_end.between(t, t + timedelta(days=60)),
                                                    Asset.status.notin_([AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value]))
                                .order_by(Asset.warranty_end).limit(200)).scalars():
        days = (a.warranty_end - t).days
        out.append(Alert(f"warranty:{a.id}:{a.warranty_end}", "Warranty", "medium" if days > 30 else "high",
                         f"Warranty of {a.tag} ends in {days} days", a.name,
                         url_for("assets.detail", asset_id=a.id), a.warranty_end, dept(a)))

    # PM / calibration / safety: overdue or due within 7 days
    if can(P.SERVICE_VIEW) or can(P.PM_MANAGE) or user.role == Role.INCHARGE.value:
        for wo in db.session.execute(select(WorkOrder).where(WorkOrder.status == "open", WorkOrder.asset_id.in_(visible),
                                                             WorkOrder.due_date <= t + timedelta(days=7))
                                     .order_by(WorkOrder.due_date).limit(300)).scalars():
            overdue = (t - wo.due_date).days
            esc = overdue > esc_days and wo.asset.criticality == "High"
            out.append(Alert(f"wo:{wo.id}", wo.type_label, "critical" if esc else ("high" if overdue > 0 else "medium"),
                             (f"{wo.type_label} OVERDUE by {overdue} days" if overdue > 0 else f"{wo.type_label} due {wo.due_date:%d-%m-%Y}")
                             + f" — {wo.asset.tag}", wo.asset.name, url_for("service.work_order", wo_id=wo.id),
                             wo.due_date, dept(wo.asset), esc))

    # Open tickets older than 48 h, or critical
    if can(P.SERVICE_VIEW) or can(P.TICKET_MANAGE):
        for tk in db.session.execute(select(Ticket).where(Ticket.status.in_(ACTIVE), Ticket.asset_id.in_(visible))
                                     .order_by(Ticket.opened_at).limit(200)).scalars():
            age_h = tk.downtime_minutes // 60
            if age_h < 48 and tk.priority != "critical":
                continue
            esc = age_h > esc_days * 24 and tk.asset.criticality == "High"
            out.append(Alert(f"ticket:{tk.id}:{tk.status}", "Breakdown", "critical" if esc or tk.priority == "critical" else "high",
                             f"{tk.number} open for {age_h // 24}d {age_h % 24}h — {tk.asset.tag}", tk.problem[:100],
                             url_for("service.ticket", ticket_id=tk.id), None, dept(tk.asset), esc))

    # EAMS FR-7.1 / FR-4.4: approvals, QA and SLA escalations
    from .tickets import qa_required
    if can(P.TICKET_APPROVE):
        for tk in db.session.execute(select(Ticket).where(Ticket.asset_id.in_(visible), Ticket.approved_at.is_(None),
                                                          Ticket.status.in_(ACTIVE)).order_by(Ticket.opened_at)).scalars():
            out.append(Alert(f"approve:{tk.id}", "Approval", "critical" if tk.priority == "critical" else "medium",
                             f"Approve {tk.number} — {tk.asset.tag}", tk.problem[:100],
                             url_for("service.ticket", ticket_id=tk.id), None, dept(tk.asset)))
        for tk in db.session.execute(select(Ticket).where(Ticket.asset_id.in_(visible), Ticket.status.in_(ACTIVE),
                                                          Ticket.escalation_level >= 2)).scalars():
            out.append(Alert(f"sla:{tk.id}:{tk.escalation_level}", "SLA", "critical",
                             f"{tk.number} past its resolution time (escalation level {tk.escalation_level}) — {tk.asset.tag}",
                             tk.problem[:100], url_for("service.ticket", ticket_id=tk.id), None, dept(tk.asset), True))
    if can(P.QA_VERIFY):
        for tk in db.session.execute(select(Ticket).where(Ticket.asset_id.in_(visible),
                                                          Ticket.status == "resolved")).scalars():
            if qa_required(tk):
                out.append(Alert(f"qa:{tk.id}", "QA", "high", f"QA verification needed: {tk.number} — {tk.asset.tag}",
                                 tk.problem[:100], url_for("service.ticket", ticket_id=tk.id), None, dept(tk.asset)))

    # EAMS FR-5.1 / FR-5.2: QA holds and out-of-tolerance investigations
    if can(P.QA_HOLD) or can(P.PM_MANAGE):
        from ..models import OotInvestigation
        from . import calibration as cal
        for a in db.session.execute(select(Asset).where(Asset.id.in_(visible),
                                                        Asset.status == AssetStatus.ON_HOLD.value)).scalars():
            reasons = cal.overdue(a)
            if reasons:
                out.append(Alert(f"hold:{a.id}", "Calibration", "critical", f"{a.tag} on QA hold — calibration overdue",
                                 "; ".join(reasons)[:150], url_for("assets.detail", asset_id=a.id), None, dept(a), True))
            elif can(P.QA_HOLD) and not cal.open_investigations(a):
                out.append(Alert(f"release:{a.id}", "Calibration", "medium", f"{a.tag} on hold, calibration now current",
                                 "Review and release the hold if it is safe", url_for("assets.detail", asset_id=a.id),
                                 None, dept(a)))
        if can(P.QA_HOLD):
            for inv in db.session.execute(select(OotInvestigation).where(OotInvestigation.status == "open",
                                                                         OotInvestigation.asset_id.in_(visible))).scalars():
                out.append(Alert(f"oot:{inv.id}", "OOT", "high", f"{inv.number}: {inv.asset.tag} out of tolerance",
                                 f"{inv.pending} item(s) to review", url_for("calibration.oot", oot_id=inv.id), None,
                                 dept(inv.asset)))

    # EAMS FR-3.2 / FR-5.3: swaps past due back, claims past the vendor response time
    if can(P.SWAP_MANAGE) or can(P.SERVICE_VIEW):
        from .swaps import overdue as overdue_swaps
        visible_ids = set(db.session.execute(select(Asset.id).where(Asset.id.in_(visible))).scalars())
        for sw in overdue_swaps():
            if sw.primary_id in visible_ids:
                out.append(Alert(f"swap:{sw.id}", "Swap", "high", f"{sw.number}: {sw.primary.tag} due back {sw.due_back:%d-%m-%Y}",
                                 f"{sw.standin.tag} is still standing in", url_for("support.swaps"), sw.due_back,
                                 dept(sw.primary)))
    if can(P.CLAIM_MANAGE):
        from ..models import ServiceClaim
        for c in db.session.execute(select(ServiceClaim).where(ServiceClaim.status == "open",
                                                               ServiceClaim.asset_id.in_(visible))).scalars():
            if c.response_met is False:
                out.append(Alert(f"claim:{c.id}", "Vendor", "high", f"{c.number}: {c.supplier.name} has not attended",
                                 f"{c.asset.tag} — response time {c.contract.response_hours} h passed",
                                 url_for("support.claim", claim_id=c.id), None, dept(c.asset)))

    # EAMS FR-4.6: telemetry readings persistently outside their limits
    if can(P.SERVICE_VIEW):
        from ..models import TelemetryBreach
        for b in db.session.execute(select(TelemetryBreach).where(TelemetryBreach.status == "open",
                                                                  TelemetryBreach.asset_id.in_(visible))).scalars():
            out.append(Alert(f"telemetry:{b.id}", "Telemetry", b.rule.priority if b.rule.priority in ("critical", "high") else "medium",
                             f"{b.asset.tag}: {b.rule.name}",
                             f"{b.rule.metric} {b.last_value.normalize():f} outside {b.rule.limits_label}"
                             + (f" · {b.ticket.number}" if b.ticket else ""),
                             url_for("telemetry.asset", asset_id=b.asset.id, metric=b.rule.metric), None, dept(b.asset)))

    # Open recalls / safety incidents with units still pending
    if can(P.SERVICE_VIEW) or can(P.INCIDENT_MANAGE):
        from .incidents import pending
        for inc in db.session.execute(select(Incident).where(Incident.status == "open")).scalars():
            n = len([u for u in pending(inc) if can(P.ASSET_VIEW)])
            if inc.units and n:
                out.append(Alert(f"incident:{inc.id}:{n}", inc.kind_label, "critical" if inc.kind == "recall" else "high",
                                 f"{inc.number}: {n} unit(s) without final action", inc.title,
                                 url_for("service.incident", incident_id=inc.id)))

    # AMC / CMC expiring at 90 / 60 / 30 days, and missed visits
    if can(P.CONTRACT_VIEW):
        for c in db.session.execute(select(Contract).where(Contract.active.is_(True), Contract.end_date >= t - timedelta(days=30))).scalars():
            days = (c.end_date - t).days
            milestone = next((m for m in (30, 60, 90) if days <= m), None)
            if milestone is not None:
                out.append(Alert(f"contract:{c.id}:{milestone}", c.contract_type,
                                 "high" if days <= 30 else "medium",
                                 f"{c.contract_type} {c.number} {'expired' if days < 0 else f'ends in {days} days'}",
                                 f"{c.supplier.name} · {len(c.assets)} asset(s)", url_for("service.contract", contract_id=c.id), c.end_date))
            vs = contract_visit_status(c)
            if vs["missed"] > 0 and days >= 0:
                out.append(Alert(f"visits:{c.id}:{vs['expected']}", c.contract_type, "medium",
                                 f"{c.number}: {vs['missed']} service visit(s) missed", c.supplier.name,
                                 url_for("service.contract", contract_id=c.id)))

    # Overdue loans
    for tr in db.session.execute(overdue_loans()).scalars():
        if tr.asset_id and (can(P.TRANSFER_REQUEST) or can(P.TRANSFER_DECIDE)):
            out.append(Alert(f"loan:{tr.id}", "Loan", "high", f"Loan of {tr.asset.tag} overdue since {tr.return_due:%d-%m-%Y}",
                             f"With {tr.to_department.name}", url_for("control.transfers"), tr.return_due,
                             tr.to_department.name))

    # Transfers waiting for this user's decision
    if can(P.TRANSFER_DECIDE):
        for tr in db.session.execute(select(Transfer).where(Transfer.status == TransferStatus.PENDING.value)).scalars():
            if can_decide(user, tr):
                out.append(Alert(f"transfer:{tr.id}", "Transfer", "medium", f"Accept or reject transfer of {tr.asset.tag}",
                                 f"From {tr.from_department.name if tr.from_department else 'Store'} to {tr.to_department.name}",
                                 url_for("control.transfers"), None, tr.to_department.name))

    # Disposal requests waiting for approval
    if can(P.DISPOSAL_APPROVE):
        for d in db.session.execute(select(Disposal).where(Disposal.status == DisposalStatus.REQUESTED.value)).scalars():
            if d.requested_by_id != user.id and (not d.finance_required or user.role in (Role.FINANCE.value,)):
                out.append(Alert(f"disposal:{d.id}", "Disposal", "medium", f"Disposal of {d.asset.tag} awaiting approval",
                                 d.reason[:100], url_for("control.disposal", disposal_id=d.id)))

    # Spare parts: out of stock, at reorder level, expired or expiring (FR-6.1)
    if can(P.STOCK_MANAGE):
        from .stock import balances, fmt_qty
        for b in balances():
            if b.state == "ok":
                continue
            url = url_for("stock.part", part_id=b.part.id)
            if b.state in ("out", "low"):
                out.append(Alert(f"stock:{b.part.id}:{b.stock_point.id}:{b.state}", "Spares",
                                 "high" if b.state == "out" else "medium",
                                 f"{b.part.code} {'out of stock' if b.state == 'out' else 'at reorder level'} at {b.stock_point.name}",
                                 f"{b.part.name} · available {fmt_qty(b.available)} {b.part.unit}", url))
            elif b.expired_qty:
                out.append(Alert(f"stock-expired:{b.part.id}:{b.stock_point.id}:{b.expired_qty}", "Spares", "high",
                                 f"{fmt_qty(b.expired_qty)} {b.part.unit} of {b.part.code} expired at {b.stock_point.name}",
                                 "Remove from use and adjust the count", url))
            else:
                out.append(Alert(f"stock-expiry:{b.part.id}:{b.stock_point.id}:{b.next_expiry}", "Spares", "medium",
                                 f"{b.part.code} at {b.stock_point.name} expires {b.next_expiry:%d-%m-%Y}", b.part.name, url,
                                 b.next_expiry))

    acked = set(db.session.execute(select(AlertAck.alert_key).where(AlertAck.user_id == user.id)).scalars())
    out = [a for a in out if a.key not in acked]
    out.sort(key=lambda a: (not a.escalated, SEVERITY_ORDER.get(a.severity, 9), a.due or date.max))
    return out


def acknowledge(user_id: int, key: str) -> None:
    if not db.session.execute(select(AlertAck).where(AlertAck.user_id == user_id, AlertAck.alert_key == key)).first():
        db.session.add(AlertAck(user_id=user_id, alert_key=key[:120]))
