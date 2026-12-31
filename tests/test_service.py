"""Phase 2: FR-12 tickets, FR-13 PM / calibration, FR-15 incidents and recalls."""
from datetime import timedelta

import pytest

from app.models import (AssetModel, AssetStatus, Make, MaintenancePlan, Role, Ticket, WorkOrder)
from app.services import assets as asset_svc
from app.services import incidents as inc
from app.services import pm
from app.services import tickets as tk
from app.services.common import RuleError, add_months
from app.utils import today_local


@pytest.fixture()
def pumps(world, db):
    mk = Make(name="InfuMed")
    db.session.add(mk)
    db.session.flush()
    md = AssetModel(name="IP-200", make_id=mk.id)
    db.session.add(md)
    db.session.flush()
    out = []
    for i in range(4):
        a, _ = asset_svc.create({"name": "Infusion pump", "category_id": world["med"].id, "make_id": mk.id,
                                 "model_id": md.id, "serial_no": f"IP200-{1001 + i}",
                                 "location_id": world["ward"].id, "criticality": "High"}, user_id=None)
        out.append(a)
    db.session.commit()
    return {"make": mk, "model": md, "assets": out}


def test_ticket_puts_asset_under_maintenance_and_back(world, db, pumps):
    a = pumps["assets"][0]
    staff, biomed = world["users"][Role.STAFF], world["users"][Role.BIOMED]
    incharge = world["users"][Role.INCHARGE]
    t = tk.create(a, problem="Occlusion alarm keeps sounding", priority="high", user_id=staff.id)
    assert a.status == AssetStatus.UNDER_MAINTENANCE.value and t.status == "open"
    with pytest.raises(RuleError, match="approved"):
        tk.assign(t, engineer_id=biomed.id, vendor=None)
    tk.approve(t, user=incharge)
    tk.assign(t, engineer_id=biomed.id, vendor=None)
    tk.start(t)
    tk.resolve(t, work_done="Cleaned sensor", parts=None, cost="0", user_id=biomed.id)
    assert a.status == AssetStatus.IN_USE.value
    assert t.response_minutes is not None and t.repair_minutes is not None
    with pytest.raises(RuleError):
        tk.confirm(t, user=biomed, satisfied=True)  # only the reporter (or their in-charge) confirms
    tk.confirm(t, user=staff, satisfied=True)
    assert t.status == "resolved" and t.reporter_confirmed  # waits for QA and the supervisor
    if tk.qa_required(t):
        with pytest.raises(RuleError, match="QA"):
            tk.close(t, user=incharge)
        tk.qa_verify(t, user=world["users"][Role.QA], passed=True)
    tk.close(t, user=incharge)
    assert t.status == "closed" and t.closed_by_id == incharge.id
    roles = [s.role for s in tk.signoffs(t)]
    assert roles[0] == "technician" and roles[-1] == "supervisor" and "custodian" in roles


def test_ticket_refuses_secrets_and_short_problem(world, db, pumps):
    with pytest.raises(RuleError):
        tk.create(pumps["assets"][0], problem="bad", priority="high", user_id=None)
    with pytest.raises(RuleError):
        tk.create(pumps["assets"][0], problem="BitLocker recovery key 123456-123456-123456-123456-123456-123456-123456-123456",
                  priority="high", user_id=None)


def test_out_of_service_stays_after_ticket_resolves(world, db, pumps):
    a = pumps["assets"][0]
    t = tk.create(a, problem="Door latch broken", priority="high", user_id=None)
    asset_svc.change_status(a, "out_of_service", note="unsafe")
    tk.approve(t, user=world["users"][Role.PLANNER])
    tk.resolve(t, work_done="Ordered spare", parts=None, cost=None, user_id=world["users"][Role.BIOMED].id)
    assert a.status == AssetStatus.OUT_OF_SERVICE.value


def test_pm_generation_and_next_due(world, db, pumps):
    t = today_local()
    plan = MaintenancePlan(name="Pump PM", plan_type="pm", model_id=pumps["model"].id, frequency_value=3,
                           frequency_unit="months", start_date=t + timedelta(days=10), checklist=["Clean", "Alarm test"])
    far = MaintenancePlan(name="Later", plan_type="pm", model_id=pumps["model"].id, frequency_value=1,
                          frequency_unit="months", start_date=t + timedelta(days=60), checklist=["X"])
    db.session.add_all([plan, far])
    db.session.flush()
    assert pm.generate() == 4  # only the plan due within 30 days
    assert pm.generate() == 0  # idempotent
    wo = db.session.query(WorkOrder).filter_by(plan_id=plan.id).first()
    with pytest.raises(RuleError):
        pm.complete(wo, results={"Clean": "pass"}, certificate_no=None, engineer_name="E", completed_on=t,
                    notes=None, user_id=None)  # missing checklist item
    pm.complete(wo, results={"Clean": "pass", "Alarm test": "pass"}, certificate_no=None, engineer_name="E",
                completed_on=t, notes=None, user_id=None)
    assert wo.outcome == "pass" and wo.next_due == add_months(t, 3)


def test_failed_calibration_takes_asset_out_of_service(world, db, pumps):
    t = today_local()
    plan = MaintenancePlan(name="Cal", plan_type="calibration", asset_id=pumps["assets"][1].id, frequency_value=12,
                           frequency_unit="months", start_date=t - timedelta(days=5), checklist=["Flow accuracy"])
    db.session.add(plan)
    db.session.flush()
    pm.generate()
    wo = db.session.query(WorkOrder).filter_by(plan_id=plan.id).one()
    with pytest.raises(RuleError):  # certificate required for calibration
        pm.complete(wo, results={"Flow accuracy": "fail"}, certificate_no="", engineer_name="Lab", completed_on=t,
                    notes=None, user_id=None)
    with pytest.raises(RuleError, match="reference standard"):  # traceability (EAMS FR-5.1)
        pm.complete(wo, results={"Flow accuracy": "fail"}, certificate_no="CAL-1", engineer_name="Lab", completed_on=t,
                    notes=None, user_id=None)
    pm.complete(wo, results={"Flow accuracy": "fail"}, certificate_no="CAL-1", engineer_name="Lab", completed_on=t,
                notes=None, user_id=None, reference_standard="Lab analyser", reference_cert_no="NABL-1",
                reference_cert_expiry=t + timedelta(days=90))
    a = pumps["assets"][1]
    assert a.status == AssetStatus.OUT_OF_SERVICE.value
    assert db.session.query(Ticket).filter_by(asset_id=a.id, source="pm_fail").count() == 1
    assert wo.done_on_time is False  # done 5 days after the due date: recorded as late


def test_recall_by_serial_range_and_closure_rules(world, db, pumps):
    store, biomed = world["users"][Role.STORE], world["users"][Role.BIOMED]
    r = inc.create(kind="recall", title="Free-flow risk", description="Field safety notice", severity="critical",
                   occurred_on=today_local(), reference="FSCA-1", user_id=store.id, model_id=pumps["model"].id,
                   serial_from="IP200-1001", serial_to="IP200-1003")
    units = inc.select_units(model_id=pumps["model"].id, serial_from="ip200-1001", serial_to="IP200-1003")
    assert [a.serial_no for a in units] == ["IP200-1001", "IP200-1002", "IP200-1003"]
    inc.add_units(r, units, out_of_service=True)
    assert all(a.status == AssetStatus.OUT_OF_SERVICE.value for a in units)
    assert inc.open_safety_flags(units[0]) == [r]
    assert inc.open_safety_flags(pumps["assets"][3]) == []
    db.session.flush()
    for u in r.units[:2]:
        inc.record_action(u, action="repaired", note="Latch replaced", user_id=biomed.id)
    with pytest.raises(RuleError, match="final action"):
        inc.close(r, user=biomed, root_cause="", corrective_action="Latch kits fitted")
    inc.record_action(r.units[2], action="replaced", note="Unit swapped", user_id=biomed.id)
    with pytest.raises(RuleError, match="other than"):
        inc.close(r, user=store, root_cause="", corrective_action="Latch kits fitted")
    inc.close(r, user=biomed, root_cause="", corrective_action="Latch kits fitted")
    assert r.status == "closed"
    assert units[0].status == AssetStatus.IN_USE.value  # repaired unit back in use
    assert inc.open_safety_flags(units[0]) == []


def test_floor_staff_reports_fault_from_scan(as_role, world, db, pumps):
    c = as_role(Role.STAFF)
    a = pumps["assets"][0]
    r = c.post(f"/assets/{a.id}/report-fault", data={"problem": "Screen is blank", "priority": "high", "scanned": "1"})
    assert r.status_code == 302
    t = db.session.query(Ticket).one()
    assert t.source == "scan" and t.reported_by_id == world["users"][Role.STAFF].id
    assert c.get(f"/tickets/{t.id}").status_code == 200
    assert c.get("/pm").status_code == 403  # staff do not see work orders


def test_engineer_cannot_manage_other_class(as_role, world, db, pumps):
    c = as_role(Role.IT)
    a = pumps["assets"][0]
    t = tk.create(a, problem="Medical fault here", priority="low", user_id=None)
    db.session.commit()
    assert c.get(f"/tickets/{t.id}").status_code == 403
