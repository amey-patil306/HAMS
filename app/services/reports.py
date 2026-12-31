"""FR-21 reports. Every report takes a date range and department, is limited to what the user
may see, and exports to Excel and PDF with the hospital header, who prepared it, when, and
page numbers. Totals are computed from the same rows that are shown."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from ..extensions import db
from ..models import (Asset, AssetEvent, AssetStatus, AuditEntry, Contract, Disposal, EventType, Incident, Ticket,
                      Transfer, Verification, WorkOrder)
from ..security import P, can, hidden_fields, scope_assets
from ..utils import IST, fmt_date, fmt_datetime, fmt_money
from . import depreciation as dep
from .common import today
from .control import contract_visit_status
from .tickets import fmt_minutes


@dataclass
class Params:
    date_from: date | None = None
    date_to: date | None = None
    department_id: int | None = None
    fy: int | None = None
    tag: str | None = None


@dataclass
class ReportData:
    columns: list[str]
    rows: list[list]
    totals: list[tuple[str, str]] = field(default_factory=list)
    note: str = ""


@dataclass(frozen=True)
class ReportDef:
    key: str
    title: str
    permission: P
    func: object
    uses_dates: bool = True
    uses_fy: bool = False
    uses_tag: bool = False
    date_label: str = "Date"


def _range(p: Params):
    start = datetime.combine(p.date_from, time.min, tzinfo=IST) if p.date_from else None
    end = datetime.combine(p.date_to + timedelta(days=1), time.min, tzinfo=IST) if p.date_to else None
    return start, end


def _visible_ids(p: Params):
    stmt = scope_assets(select(Asset.id))
    if p.department_id:
        stmt = stmt.where(Asset.department_id == p.department_id)
    return stmt.scalar_subquery()


def _between(col, p: Params, is_datetime=False):
    conds = []
    if is_datetime:
        s, e = _range(p)
        if s:
            conds.append(col >= s)
        if e:
            conds.append(col < e)
    else:
        if p.date_from:
            conds.append(col >= p.date_from)
        if p.date_to:
            conds.append(col <= p.date_to)
    return conds


def _dept(a):
    return a.department.name if a.department else ""


# ----------------------------------------------------------------------------- the reports

def r_register(p: Params) -> ReportData:
    fin = "cost" not in hidden_fields()
    stmt = select(Asset).where(Asset.id.in_(_visible_ids(p)), *_between(Asset.purchase_date, p)).order_by(Asset.tag)
    assets = db.session.execute(stmt).scalars().all()
    cols = ["Tag", "Name", "Category", "Make / model", "Serial", "Department", "Location", "Status", "Purchase date",
            "Warranty end"] + (["Cost"] if fin else [])
    rows = [[a.tag, a.name, a.category.name if a.category else "", a.model.full_name if a.model else (a.make.name if a.make else ""),
             a.serial_no or "", _dept(a), a.location.name if a.location else "", a.status_label, a.purchase_date,
             a.warranty_end] + ([a.cost] if fin else []) for a in assets]
    counts = {}
    for a in assets:
        counts[a.status_label] = counts.get(a.status_label, 0) + 1
    totals = [("Assets", str(len(assets)))] + [(k, str(v)) for k, v in sorted(counts.items())]
    if fin:
        totals.append(("Total cost", fmt_money(sum((a.cost or 0 for a in assets), Decimal(0)))))
    return ReportData(cols, rows, totals, "Date range filters on purchase date.")


def r_history(p: Params) -> ReportData:
    from .assets import find_by_code
    from ..security import can_see_asset
    a = find_by_code(p.tag or "")
    if a is None or not can_see_asset(a):
        return ReportData(["Message"], [["Enter the tag of an asset you can see."]])
    rows = []
    for e in db.session.execute(select(AssetEvent).where(AssetEvent.asset_id == a.id, *_between(AssetEvent.at, p, True))
                                .order_by(AssetEvent.at)).scalars():
        place = " → ".join(x for x in [e.from_department.name if e.from_department else "",
                                        e.to_department.name if e.to_department else ""] if x) if e.event_type in ("moved", "correction") else ""
        rows.append([e.at, e.type_label, e.user.full_name if e.user else "System", place,
                     (e.note or "") + (f" (received by {e.person})" if e.person and "custodian" not in hidden_fields() else "")])
    for t in db.session.execute(select(Ticket).where(Ticket.asset_id == a.id)).scalars():
        rows.append([t.opened_at, f"Ticket {t.number}", t.reported_by.full_name if t.reported_by else "",
                     t.status_enum.label, f"{t.problem} | Work: {t.work_done or ''} | Downtime {fmt_minutes(t.downtime_minutes)}"])
    rows.sort(key=lambda r: r[0])
    return ReportData(["When", "What", "By", "Status / movement", "Details"], rows,
                      [("Asset", f"{a.tag} — {a.name}"), ("Status now", a.status_label), ("Department", _dept(a)),
                       ("Entries", str(len(rows)))])


def r_pm(p: Params) -> ReportData:
    stmt = select(WorkOrder).where(WorkOrder.asset_id.in_(_visible_ids(p)), WorkOrder.status != "cancelled",
                                   *_between(WorkOrder.due_date, p)).order_by(WorkOrder.due_date)
    rows, on_time, late, overdue, open_ = [], 0, 0, 0, 0
    t = today()
    for wo in db.session.execute(stmt).scalars():
        if wo.status == "done":
            state = "On time" if wo.done_on_time else "Late"
            on_time += wo.done_on_time
            late += not wo.done_on_time
        elif wo.due_date < t:
            state, overdue = "OVERDUE", overdue + 1
        else:
            state, open_ = "Not yet due", open_ + 1
        rows.append([wo.number, wo.asset.tag, wo.asset.name, wo.asset.criticality or "", _dept(wo.asset), wo.type_label,
                     wo.due_date, wo.completed_on, (wo.outcome or "").upper(), wo.certificate_no or "", state])
    due = on_time + late + overdue
    pct = f"{(on_time * 100 / due):.1f}%" if due else "—"
    return ReportData(["WO", "Tag", "Asset", "Criticality", "Department", "Type", "Due", "Done", "Result", "Certificate",
                       "Compliance"], rows,
                      [("Due in period", str(due)), ("Done on time", str(on_time)), ("Done late", str(late)),
                       ("Overdue", str(overdue)), ("Compliance (on time / due)", pct), ("Not yet due", str(open_))])


def r_breakdown(p: Params) -> ReportData:
    fin = "cost" not in hidden_fields()
    stmt = select(Ticket).where(Ticket.asset_id.in_(_visible_ids(p)), *_between(Ticket.opened_at, p, True)).order_by(Ticket.opened_at)
    tickets = db.session.execute(stmt).scalars().all()
    rows = [[t.number, t.asset.tag, t.asset.name, _dept(t.asset), t.priority_label, t.opened_at, t.status_enum.label,
             fmt_minutes(t.response_minutes), fmt_minutes(t.repair_minutes), fmt_minutes(t.downtime_minutes)]
            + ([t.cost] if fin else []) for t in tickets]
    resp = [t.response_minutes for t in tickets if t.response_minutes is not None]
    rep = [t.repair_minutes for t in tickets if t.repair_minutes is not None]
    totals = [("Tickets", str(len(tickets))), ("Still open", str(sum(t.status_enum.active for t in tickets))),
              ("Average response", fmt_minutes(sum(resp) // len(resp)) if resp else "—"),
              ("Average repair", fmt_minutes(sum(rep) // len(rep)) if rep else "—"),
              ("Total downtime", fmt_minutes(sum(t.downtime_minutes or 0 for t in tickets)))]
    if fin:
        totals.append(("Repair cost", fmt_money(sum((t.cost or 0 for t in tickets), Decimal(0)))))
    return ReportData(["Ticket", "Tag", "Asset", "Department", "Priority", "Opened", "Status", "Response", "Repair",
                       "Downtime"] + (["Cost"] if fin else []), rows, totals)


def r_amc(p: Params) -> ReportData:
    fin = can(P.FINANCE_VIEW)
    stmt = select(Contract).order_by(Contract.end_date)
    if p.date_from:
        stmt = stmt.where(Contract.end_date >= p.date_from)
    if p.date_to:
        stmt = stmt.where(Contract.start_date <= p.date_to)
    rows = []
    for c in db.session.execute(stmt).scalars():
        assets = [a for a in c.assets if not p.department_id or a.department_id == p.department_id]
        if p.department_id and not assets:
            continue
        vs = contract_visit_status(c)
        rows.append([c.number, c.contract_type, c.supplier.name, c.start_date, c.end_date, len(assets),
                     c.visits_per_year, vs["done"], vs["missed"], "Expired" if vs["days_left"] < 0 else f"{vs['days_left']} days"]
                    + ([c.value] if fin else []))
    totals = [("Contracts", str(len(rows))), ("Missed visits", str(sum(r[8] for r in rows)))]
    if fin:
        totals.append(("Contract value", fmt_money(sum((r[-1] or 0 for r in rows), Decimal(0)))))
    return ReportData(["Contract", "Type", "Supplier", "Start", "End", "Assets", "Visits / yr", "Visits done", "Missed",
                       "Remaining"] + (["Value"] if fin else []), rows, totals)


def r_incidents(p: Params) -> ReportData:
    stmt = select(Incident).where(*_between(Incident.occurred_on, p)).order_by(Incident.occurred_on)
    rows = []
    vis = set(db.session.execute(select(Asset.id).where(Asset.id.in_(_visible_ids(p)))).scalars())
    for i in db.session.execute(stmt).scalars():
        units = [u for u in i.units if u.asset_id in vis]
        if (p.department_id or units != i.units) and not units and i.units:
            continue
        rows.append([i.number, i.kind_label, i.reference or "", i.title, i.severity.capitalize(), i.occurred_on,
                     len(units), sum(1 for u in units if u.action in ("inspected_ok", "repaired", "replaced", "removed")),
                     i.status.capitalize(), i.closure_approved_by.full_name if i.closure_approved_by else ""])
    return ReportData(["Number", "Type", "Reference", "Title", "Severity", "Date", "Units", "Units actioned", "Status",
                       "Closure approved by"], rows,
                      [("Records", str(len(rows))), ("Open", str(sum(1 for r in rows if r[8] == "Open")))])


def r_movement(p: Params) -> ReportData:
    stmt = select(AssetEvent).where(AssetEvent.asset_id.in_(_visible_ids(p)),
                                    AssetEvent.event_type.in_([EventType.MOVED.value, EventType.CORRECTION.value,
                                                               EventType.TRANSFER.value]),
                                    *_between(AssetEvent.at, p, True)).order_by(AssetEvent.at)
    rows = [[e.at, e.asset.tag, e.asset.name, e.type_label, e.from_department.name if e.from_department else "Store",
             e.to_department.name if e.to_department else "Store", e.user.full_name if e.user else "System", e.note or ""]
            for e in db.session.execute(stmt).scalars()]
    return ReportData(["When", "Tag", "Asset", "Type", "From", "To", "By", "Note"], rows, [("Movements", str(len(rows)))])


def r_verification(p: Params) -> ReportData:
    from .control import verification_result
    stmt = select(Verification).where(*_between(Verification.created_at, p, True)).order_by(Verification.id)
    if p.department_id:
        stmt = stmt.where(Verification.department_id == p.department_id)
    rows = []
    for v in db.session.execute(stmt).scalars():
        r = verification_result(v)
        rows.append([v.id, v.scope_label, v.created_at, v.started_by.full_name, len(r["found"]), len(r["not_found"]),
                     len(r["elsewhere"]), "Signed off" if v.status == "signed_off" else "Open",
                     v.signed_by.full_name if v.signed_by else "", v.signed_at])
    return ReportData(["#", "Scope", "Started", "By", "Found", "Not found", "Belongs elsewhere", "Status", "Signed by",
                       "Signed on"], rows, [("Verifications", str(len(rows))), ("Not found (total)", str(sum(r[5] for r in rows)))])


def r_disposal(p: Params) -> ReportData:
    fin = can(P.FINANCE_VIEW)
    stmt = select(Disposal).where(Disposal.asset_id.in_(_visible_ids(p)), *_between(Disposal.created_at, p, True)).order_by(Disposal.id)
    rows = [[d.asset.tag, d.asset.name, _dept(d.asset), d.reason, d.status.capitalize(), d.requested_by.full_name,
             d.approved_by.full_name if d.approved_by else "", d.method or "", d.disposal_date,
             "Yes" if d.data_wipe_confirmed else ""] + ([d.book_value, d.value_realised] if fin else [])
            for d in db.session.execute(stmt).scalars()]
    totals = [("Requests", str(len(rows))), ("Disposed", str(sum(1 for r in rows if r[4] == "Disposed")))]
    if fin:
        totals.append(("Value realised", fmt_money(sum((r[-1] or 0 for r in rows), Decimal(0)))))
    return ReportData(["Tag", "Asset", "Department", "Reason", "Status", "Requested by", "Approved by", "Method",
                       "Disposed on", "Data wiped"] + (["Book value", "Realised"] if fin else []), rows, totals)


def r_depreciation(p: Params) -> ReportData:
    year = p.fy or dep.fy_of(today())
    rows, closed = dep.fy_rows(year)
    if p.department_id:
        rows = [r for r in rows if r["department_id"] == p.department_id]
    t = dep.totals(rows)
    out = [[r["tag"], r["name"], r["category"], r["department"], r["method"], r["life"], r["capitalised"], r["cost"],
            r["opening"], r["additions"], r["depreciation"], r["disposals"], r["closing"], r["sale_value"], r["gain_loss"]]
           for r in rows]
    return ReportData(["Tag", "Asset", "Category", "Department", "Method", "Life", "Capitalised", "Cost", "Opening",
                       "Additions", "Depreciation", "Disposals", "Closing", "Sale value", "Gain / loss"], out,
                      [("Financial year", dep.fy_label(year) + (" (closed — frozen figures)" if closed else " (open)")),
                       ("Opening", fmt_money(t["opening"])), ("Additions", fmt_money(t["additions"])),
                       ("Depreciation", fmt_money(t["depreciation"])), ("Disposals", fmt_money(t["disposals"])),
                       ("Closing", fmt_money(t["closing"])), ("Gain / loss on disposal", fmt_money(t["gain_loss"]))],
                      "Assets without cost or capitalisation date (purchase / invoice / installation date) are excluded. "
                      "Figures are estimates until Finance signs off (PRD FR-20).")


def r_tco(p: Params) -> ReportData:
    """EAMS FR-6.5: lifetime cost of ownership per asset."""
    from . import tco as tco_svc
    assets = db.session.execute(select(Asset).where(Asset.id.in_(_visible_ids(p))).order_by(Asset.tag)).scalars().all()
    data = tco_svc.tco([a.id for a in assets])
    rows, sums = [], dict.fromkeys(tco_svc.COMPONENTS + ("total",), Decimal(0))
    for a in assets:
        d = data[a.id]
        rows.append([a.tag, a.name, a.category.name if a.category else "", _dept(a)]
                    + [d[k] for k in tco_svc.COMPONENTS] + [d["total"]])
        for k in sums:
            sums[k] += d[k]
    rows.sort(key=lambda r: r[-1], reverse=True)
    totals = [(tco_svc.COMPONENT_LABELS[k], fmt_money(sums[k])) for k in tco_svc.COMPONENTS]
    totals += [("Total cost of ownership", fmt_money(sums["total"])),
               ("Average per asset", fmt_money(sums["total"] / len(assets)) if assets else "—")]
    return ReportData(["Tag", "Asset", "Category", "Department"]
                      + [tco_svc.COMPONENT_LABELS[k] for k in tco_svc.COMPONENTS] + ["TCO"], rows, totals,
                      f"Lifetime figures. Labour at ₹{tco_svc.labour_rate()}/hour (Settings); breakdown labour uses the "
                      "minutes recorded, else repair time. AMC value is split equally across the assets a contract covers.")


def r_tco_class(p: Params) -> ReportData:
    """EAMS FR-6.5: cost of ownership rolled up by category (asset class)."""
    from . import tco as tco_svc
    assets = db.session.execute(select(Asset).where(Asset.id.in_(_visible_ids(p)))).scalars().all()
    data = tco_svc.tco([a.id for a in assets])
    groups: dict[str, dict] = {}
    for a in assets:
        g = groups.setdefault(a.category.name if a.category else "(none)",
                              {"n": 0, **dict.fromkeys(tco_svc.COMPONENTS + ("total",), Decimal(0))})
        g["n"] += 1
        for k in tco_svc.COMPONENTS + ("total",):
            g[k] += data[a.id][k]
    rows = [[name, g["n"]] + [g[k] for k in tco_svc.COMPONENTS] + [g["total"], g["total"] / g["n"]]
            for name, g in sorted(groups.items(), key=lambda kv: kv[1]["total"], reverse=True)]
    grand = sum((g["total"] for g in groups.values()), Decimal(0))
    return ReportData(["Category", "Assets"] + [tco_svc.COMPONENT_LABELS[k] for k in tco_svc.COMPONENTS]
                      + ["TCO", "Average per asset"], rows,
                      [("Categories", str(len(rows))), ("Assets", str(len(assets))), ("Total cost of ownership", fmt_money(grand))])


def r_kpi(p: Params) -> ReportData:
    """EAMS Step 10 core KPIs."""
    from . import tco as tco_svc
    k = tco_svc.kpis(_visible_ids(p), p.date_from, p.date_to)
    pct = lambda v: f"{v:.1f}%" if v is not None else "—"  # noqa: E731
    rows = [
        ["MTBF (mean time between failures)", f"{k['mtbf_hours']:.0f} hours" if k["mtbf_hours"] is not None else "—",
         f"Operating hours of {k['assets']} in-service assets, less downtime, / {k['failures']} breakdowns"],
        ["MTTR (mean time to repair)", fmt_minutes(k["mttr_minutes"]) if k["mttr_minutes"] is not None else "—",
         "Average from work started to completed, for breakdowns completed in the period"],
        ["PM compliance", pct(k["pm_compliance"]), f"{k['pm_on_time']} of {k['pm_due']} PM / calibration / safety jobs due were done on time"],
        ["Calibration overdue", pct(k["calibration_overdue"]), "Share of calibration and safety schedules overdue today"],
        ["Spare stockout rate", pct(k["stockout_rate"]), f"{k['stock_out']} of {k['stock_tracked']} part x stock point balances with a reorder rule are out of stock today"],
        ["OEE", "—", "Needs production / telemetry integration (not connected)"],
    ]
    if can(P.FINANCE_VIEW):
        ids = list(db.session.execute(select(Asset.id).where(Asset.id.in_(_visible_ids(p)))).scalars())
        total = sum((r["total"] for r in tco_svc.tco(ids).values()), Decimal(0))
        rows.append(["Asset TCO", fmt_money(total), f"Lifetime cost of ownership of {len(ids)} assets "
                                                    f"(average {fmt_money(total / len(ids)) if ids else '—'})"])
    return ReportData(["KPI", "Value", "How it is worked out"], rows,
                      [("Period", f"{fmt_date(k['start'])} to {fmt_date(k['end'])}")],
                      "Without dates, the last 12 months are used.")


def r_chargeback(p: Params) -> ReportData:
    """EAMS FR-6.3: spares charged to departments (cost plus stock-point markup, capped at MRP)."""
    from ..models import StockMove
    stmt = select(StockMove).where(StockMove.charge_department_id.isnot(None), *_between(StockMove.at, p, True))
    if p.department_id:
        stmt = stmt.where(StockMove.charge_department_id == p.department_id)
    stmt = stmt.where((StockMove.asset_id.is_(None)) | StockMove.asset_id.in_(_visible_ids(p)))
    rows, per_dept = [], {}
    for m in db.session.execute(stmt.order_by(StockMove.at)).scalars():
        dept = m.charge_department.name if m.charge_department else ""
        job = m.ticket.number if m.ticket else (m.work_order.number if m.work_order else "")
        rows.append([m.at, dept, m.part.code, m.part.name, m.kind_label, m.qty, m.asset.tag if m.asset else "", job,
                     -Decimal(m.value), m.charge_amount])
        per_dept[dept] = per_dept.get(dept, Decimal(0)) + Decimal(m.charge_amount or 0)
    totals = [(f"Charged to {d}", fmt_money(v)) for d, v in sorted(per_dept.items())]
    totals.append(("Total charged", fmt_money(sum(per_dept.values(), Decimal(0)))))
    return ReportData(["When", "Department", "Part", "Description", "Movement", "Qty", "Asset", "Job", "Cost", "Charged"],
                      rows, totals, "Returns appear as negative charges.")


def r_audit(p: Params) -> ReportData:
    stmt = select(AuditEntry).where(*_between(AuditEntry.at, p, True)).order_by(AuditEntry.id.desc()).limit(20000)
    rows = []
    for e in db.session.execute(stmt).scalars():
        ch = "; ".join(f"{k}: {v[0]} → {v[1]}" for k, v in (e.changes or {}).items())
        rows.append([e.at, e.username or "", e.ip or "", e.action, f"{e.entity_type or ''} {e.entity_label or e.entity_id or ''}",
                     (e.summary or "") + (" " + ch if ch else "")])
    return ReportData(["When", "User", "Device", "Action", "Record", "Details"], rows, [("Entries", str(len(rows)))])


REPORTS: dict[str, ReportDef] = {r.key: r for r in [
    ReportDef("register", "Asset register", P.REPORTS_VIEW, r_register, date_label="Purchase date"),
    ReportDef("history", "Equipment history", P.ASSET_VIEW, r_history, uses_tag=True),
    ReportDef("pm", "PM, calibration and safety compliance", P.REPORTS_VIEW, r_pm, date_label="Due date"),
    ReportDef("breakdown", "Breakdown and downtime", P.REPORTS_VIEW, r_breakdown, date_label="Opened"),
    ReportDef("amc", "AMC / CMC contracts", P.CONTRACT_VIEW, r_amc, date_label="Contract period"),
    ReportDef("incidents", "Incidents and recalls", P.REPORTS_VIEW, r_incidents, date_label="Occurred"),
    ReportDef("movement", "Movement and transfers", P.REPORTS_VIEW, r_movement),
    ReportDef("verification", "Physical verification", P.REPORTS_VIEW, r_verification, date_label="Started"),
    ReportDef("disposal", "Condemnation and disposal", P.REPORTS_VIEW, r_disposal, date_label="Requested"),
    ReportDef("depreciation", "Depreciation (financial year)", P.FINANCE_VIEW, r_depreciation, uses_dates=False, uses_fy=True),
    ReportDef("kpi", "Maintenance KPIs (MTBF, MTTR, compliance, stockouts)", P.REPORTS_VIEW, r_kpi, date_label="Period"),
    ReportDef("tco", "Total cost of ownership by asset", P.FINANCE_VIEW, r_tco, uses_dates=False),
    ReportDef("tco_class", "Total cost of ownership by category", P.FINANCE_VIEW, r_tco_class, uses_dates=False),
    ReportDef("chargeback", "Spares chargeback by department", P.FINANCE_VIEW, r_chargeback, date_label="Issued"),
    ReportDef("audit", "Audit log", P.AUDIT_VIEW, r_audit),
]}


def cell_text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, datetime):
        return fmt_datetime(v)
    if isinstance(v, date):
        return fmt_date(v)
    if isinstance(v, Decimal):
        return fmt_money(v)
    return str(v)
