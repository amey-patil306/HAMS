"""EAMS FRS slice 4: calibration control (FR-5.1), QA hold / release, out-of-tolerance impact (FR-5.2)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import AssetStatus, MaintenancePlan, OotInvestigation, Role, WorkOrder
from app.services import calibration as cal
from app.services import pm
from app.services import tickets as tk
from app.services.assets import change_status
from app.services.assets import create as create_asset
from app.services.common import RuleError
from app.utils import today_local

TOL = "Flow rate | ml/h | 100 | 95 | 105\nOcclusion pressure | mmHg | | 300 | 600"
EXT = dict(reference_standard="IDA-5 analyser", reference_cert_no="NABL-77",
           reference_cert_expiry=today_local() + timedelta(days=100))


@pytest.fixture()
def kit(db, world):
    def mk(name, crit="Medium"):
        a = create_asset({"name": name, "category_id": world["med"].id, "serial_no": f"S-{name}", "criticality": crit,
                             "department_id": world["icu"].id, "location_id": world["ward"].id}, user_id=None,
                            fields=["name", "category_id", "serial_no", "criticality", "department_id", "location_id"])[0]
        db.session.flush()
        return a
    return {"mk": mk, "u": world["users"]}


def _plan(db, asset, *, due_in=0, measurements=TOL, kind="calibration"):
    t = today_local()
    p = MaintenancePlan(name=f"Cal {asset.name}", plan_type=kind, asset_id=asset.id, frequency_value=6,
                        frequency_unit="months", start_date=t + timedelta(days=due_in), checklist=["Visual check"],
                        measurements=cal.parse_measurements(measurements) if measurements else None)
    db.session.add(p)
    db.session.flush()
    pm.generate()
    return p


def _wo(db, plan, asset):
    return db.session.query(WorkOrder).filter_by(plan_id=plan.id, asset_id=asset.id, status="open").one()


def _done(wo, flow="100", left=None, on=None, **ref):
    ref = ref or EXT
    return pm.complete(wo, results={"Visual check": "pass"}, certificate_no="C-1", engineer_name="Lab",
                       completed_on=on or today_local(), notes=None, user_id=None,
                       readings={"Flow rate": (flow, left), "Occlusion pressure": ("450", None)}, **ref)


# ----------------------------------------------------------------------------- tolerances

def test_parse_measurements_validation():
    ms = cal.parse_measurements(TOL)
    assert ms[0] == {"name": "Flow rate", "unit": "ml/h", "nominal": "100", "min": "95", "max": "105"}
    for bad in ("Flow | ml/h | 100 | 95", "Flow | ml/h | x | 95 | 105", "Flow | | 100 | 105 | 95",
                "Flow | | 120 | 95 | 105", "A | | | 1 | 2\na | | | 1 | 2"):
        with pytest.raises(RuleError):
            cal.parse_measurements(bad)


def test_in_tolerance_passes_with_certificate_expiry(db, kit):
    a = kit["mk"]("Pump A")
    wo = _done(_wo(db, _plan(db, a), a))
    assert wo.outcome == "pass" and not wo.out_of_tolerance
    assert wo.readings["Flow rate"] == {"found": "100", "left": None, "found_ok": True, "left_ok": None}
    assert wo.certificate_expires_on == wo.next_due
    assert db.session.query(OotInvestigation).count() == 0


def test_readings_required_and_numeric(db, kit):
    a = kit["mk"]("Pump B")
    wo = _wo(db, _plan(db, a), a)
    with pytest.raises(RuleError, match="as-found"):
        _done(wo, flow="")
    with pytest.raises(RuleError, match="number"):
        _done(wo, flow="abc")


def test_out_of_tolerance_failing_reading_fails_work(db, kit):
    a = kit["mk"]("Pump C")
    wo = _done(_wo(db, _plan(db, a), a), flow="110")
    assert wo.outcome == "fail" and wo.out_of_tolerance
    assert a.status == AssetStatus.OUT_OF_SERVICE.value
    inv = db.session.query(OotInvestigation).one()
    assert "Flow rate: as found 110" in inv.findings


def test_adjusted_back_into_tolerance_passes_but_opens_oot(db, kit):
    a = kit["mk"]("Pump D")
    plan = _plan(db, a, due_in=-200)
    first = _done(_wo(db, plan, a), on=today_local() - timedelta(days=190))
    second = _done(_wo(db, plan, a), flow="94", left="100")
    assert second.outcome == "pass" and second.out_of_tolerance
    assert a.status == AssetStatus.IN_USE.value  # adjusted: fit for use, but past use is reviewed
    inv = db.session.query(OotInvestigation).one()
    assert inv.last_pass_on == first.completed_on
    assert [i.kind for i in inv.impacts] == ["usage"]


# ----------------------------------------------------------------------------- reference standards

def test_reference_standard_rules(db, kit):
    std, dut = kit["mk"]("Analyser"), kit["mk"]("Pump E")
    wo = _wo(db, _plan(db, dut), dut)
    with pytest.raises(RuleError, match="reference standard"):
        _done(wo, reference_standard=None)
    with pytest.raises(RuleError, match="expired"):
        _done(wo, reference_standard="Old", reference_cert_no="X", reference_cert_expiry=today_local() - timedelta(days=1))
    with pytest.raises(RuleError, match="own reference"):
        _done(wo, reference_asset_id=dut.id)
    with pytest.raises(RuleError, match="no passing calibration"):
        _done(wo, reference_asset_id=std.id)
    _done(_wo(db, _plan(db, std), std))
    assert std in cal.reference_candidates()
    done = _done(wo, reference_asset_id=std.id)
    assert done.reference_asset_id == std.id and done.reference_cert_no == "C-1"


def test_oot_on_standard_flags_calibrations_done_with_it(db, kit):
    u = kit["u"]
    std, dut1, dut2 = kit["mk"]("Std"), kit["mk"]("Pump F"), kit["mk"]("Pump G")
    std_plan = _plan(db, std, due_in=-200)
    _done(_wo(db, std_plan, std), on=today_local() - timedelta(days=170))  # next due in ~12 days: still valid
    p1, p2 = _plan(db, dut1, due_in=-10), _plan(db, dut2, due_in=-10)
    _done(_wo(db, p1, dut1), reference_asset_id=std.id, on=today_local() - timedelta(days=5))
    _done(_wo(db, p2, dut2), reference_asset_id=std.id, on=today_local() - timedelta(days=4))
    _done(_wo(db, std_plan, std), flow="93", left="100")  # standard found out of tolerance
    inv = db.session.query(OotInvestigation).one()
    cal_items = [i for i in inv.impacts if i.kind == "calibration"]
    assert {i.asset_id for i in cal_items} == {dut1.id, dut2.id}
    with pytest.raises(RuleError):
        cal.decide(cal_items[0], user=u[Role.BIOMED], decision="repeat", note="x")  # QA only
    with pytest.raises(RuleError):
        cal.close(inv, user=u[Role.QA], conclusion="All reviewed and fine")  # items pending
    cal.decide(cal_items[0], user=u[Role.QA], decision="repeat", note="Re-calibrate with lab standard")
    again = _wo(db, cal_items[0].work_order.plan, cal_items[0].asset)
    assert again.due_date == today_local() and "Re-test" in again.notes
    with pytest.raises(RuleError):
        cal.decide(cal_items[1], user=u[Role.QA], decision="accepted", note="")  # reason needed
    cal.decide(cal_items[1], user=u[Role.QA], decision="no_impact")
    usage = next(i for i in inv.impacts if i.kind == "usage")
    cal.decide(usage, user=u[Role.QA], decision="no_impact")
    cal.add_impact(inv, user=u[Role.QA], kind="batch", reference="LOT-9", description="Infusions prepared in ward 2")
    with pytest.raises(RuleError):
        cal.close(inv, user=u[Role.QA], conclusion="Done")
    cal.decide(inv.impacts[-1], user=u[Role.QA], decision="no_impact")
    with pytest.raises(RuleError):
        cal.close(inv, user=u[Role.QA], conclusion="short")
    cal.close(inv, user=u[Role.QA], conclusion="Drift within clinical margin; one asset re-tested.")
    assert inv.status == "closed" and inv.closed_by_id == u[Role.QA].id


# ----------------------------------------------------------------------------- holds (FR-5.1 block Active)

def test_overdue_safety_critical_is_held_and_blocked(db, kit):
    u = kit["u"]
    crit, normal = kit["mk"]("Ventilator", "High"), kit["mk"]("Suction", "Low")
    _plan(db, crit, due_in=-3)
    _plan(db, normal, due_in=-3)  # generation runs the hold sweep
    assert cal.enforce() == 0     # already held; safe to re-run
    assert crit.status == AssetStatus.ON_HOLD.value and normal.status == AssetStatus.IN_USE.value
    with pytest.raises(RuleError, match="overdue calibration"):
        change_status(crit, "qa_release", note="looks fine")
    with pytest.raises(RuleError, match="overdue"):
        cal.release(crit, user=u[Role.QA], note="looks fine")
    _done(_wo(db, db.session.query(MaintenancePlan).filter_by(asset_id=crit.id).one(), crit))
    assert crit.status == AssetStatus.ON_HOLD.value  # QA still releases the tag
    assert crit in cal.releasable_holds()
    with pytest.raises(RuleError):
        cal.release(crit, user=u[Role.BIOMED], note="ok")
    cal.release(crit, user=u[Role.QA], note="Calibrated, certificate C-1")
    assert crit.status == AssetStatus.IN_USE.value


def test_grace_days_and_safety_critical_category(db, kit, world):
    from app.models import Setting
    db.session.add(Setting(key="calibration_grace_days", value="7"))
    world["med"].safety_critical = True
    a = kit["mk"]("Defib", "Low")
    _plan(db, a, due_in=-3)
    assert cal.is_safety_critical(a)
    assert cal.enforce() == 0  # within grace
    assert cal.enforce(on=today_local() + timedelta(days=5)) == 1


def test_expired_certificate_counts_as_overdue(db, kit):
    a = kit["mk"]("Monitor", "High")
    wo = _done(_wo(db, _plan(db, a), a), on=today_local() - timedelta(days=40))
    wo.certificate_expires_on = today_local() - timedelta(days=1)
    assert cal.overdue(a) and cal.enforce() == 1


def test_ticket_completion_keeps_overdue_safety_critical_on_hold(db, kit):
    u = kit["u"]
    a = kit["mk"]("Vent 2", "High")
    t = tk.create(a, problem="Alarm fault", priority="high", user_id=u[Role.PLANNER].id)
    assert a.status == AssetStatus.UNDER_MAINTENANCE.value
    _plan(db, a, due_in=-3)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.resolve(t, work_done="Fixed alarm board", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    assert a.status == AssetStatus.ON_HOLD.value


def test_qa_hold_tag_manual(db, kit):
    u = kit["u"]
    a = kit["mk"]("Scale")
    with pytest.raises(RuleError):
        cal.hold(a, user=u[Role.BIOMED], reason="suspect")
    cal.hold(a, user=u[Role.QA], reason="Suspect reading after drop")
    assert a.status == AssetStatus.ON_HOLD.value and a.status_enum.is_alarm
    cal.release(a, user=u[Role.QA], note="Checked against reference weights")
    assert a.status == AssetStatus.IN_USE.value


def test_register_and_kpi(db, kit):
    a, b = kit["mk"]("Pump H", "High"), kit["mk"]("Pump I")
    _plan(db, a, due_in=-3)
    _done(_wo(db, _plan(db, b), b))
    rows = cal.register()
    states = {r["asset"].id: r["state"] for r in rows}
    assert states[a.id] == "overdue" and states[b.id] == "ok"
    assert cal.overdue_percent(rows) == 50.0


# ----------------------------------------------------------------------------- HTTP

def test_http_calibration_screens(as_role, db, kit, world):
    a = kit["mk"]("Pump J", "High")
    plan = _plan(db, a, due_in=-3)
    pm.generate()
    db.session.commit()
    c = as_role(Role.QA)
    page = c.get("/calibration/")
    assert page.status_code == 200 and b"Calibration overdue" in page.data and b"Pump J" in page.data
    wo = _wo(db, plan, a)
    page = c.get(f"/pm/work-orders/{wo.id}")
    assert b"As found" in page.data and b"Reference standard" in page.data
    r = c.post(f"/pm/work-orders/{wo.id}", data={
        "r0": "pass", "m0_found": "94", "m0_left": "100", "m1_found": "450", "certificate_no": "C-9",
        "completed_on": today_local().isoformat(), "ref_kind": "external", "reference_standard": "IDA-5",
        "reference_cert_no": "N-1", "reference_cert_expiry": (today_local() + timedelta(days=30)).isoformat()})
    assert r.status_code == 302
    inv = db.session.query(OotInvestigation).one()
    assert c.get(f"/calibration/oot/{inv.id}").status_code == 200
    assert c.get("/calibration/oot").status_code == 200
    imp = inv.impacts[0]
    assert c.post(f"/calibration/oot/{inv.id}", data={"action": "decide", "impact_id": imp.id,
                                                      "decision": "no_impact"}).status_code == 302
    db.session.refresh(imp)
    assert imp.decision == "no_impact"
    assert c.get("/alerts").status_code == 200
    b = as_role(Role.BIOMED)
    assert b.post(f"/calibration/oot/{inv.id}", data={"action": "close", "conclusion": "x" * 20}).status_code == 403
    assert b.post(f"/assets/{a.id}/status", data={"action": "qa_hold", "note": "x"}).status_code == 403
    c = as_role(Role.ADMIN)
    r = c.post("/pm/plans/new", data={"name": "Cal plan", "plan_type": "calibration", "target": "asset",
                                      "asset_tag": a.tag, "frequency_value": "6", "frequency_unit": "months",
                                      "checklist": "Visual", "measurements": "Bad line", "start_date": today_local().isoformat()})
    assert r.status_code == 200 and b"Tolerance line 1" in r.data
