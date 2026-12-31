"""EAMS FRS slice 5b: parent-child assets, calibration dependency, BOM, document links (FR-1.3),
cost of ownership (FR-6.5), KPIs and chargeback reports (Step 10, FR-6.3)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.models import (AssetModel, AssetStatus, Contract, DocumentLink, Make, MaintenancePlan, Part, Role, StockPoint,
                        Supplier, WorkOrder)
from app.models.mixins import utcnow
from app.services import calibration as cal
from app.services import hierarchy as h
from app.services import pm, reports, stock
from app.services import tco as tco_svc
from app.services import tickets as tk
from app.services.assets import create as create_asset
from app.services.common import RuleError
from app.utils import today_local


@pytest.fixture()
def kit(db, world):
    make = Make(name="Acme")
    db.session.add(make)
    db.session.flush()
    model = AssetModel(name="Vent X", make_id=make.id, category_id=world["med"].id)
    db.session.add(model)
    db.session.flush()

    def mk(name, crit="Medium", cost="100000", model_id=None):
        a = create_asset({"name": name, "category_id": world["med"].id, "serial_no": f"S-{name}", "criticality": crit,
                          "department_id": world["icu"].id, "location_id": world["ward"].id, "cost": cost,
                          "make_id": make.id if model_id else None, "model_id": model_id}, user_id=None,
                         fields=["name", "category_id", "serial_no", "criticality", "department_id", "location_id",
                                 "cost", "make_id", "model_id"])[0]
        db.session.flush()
        return a
    sp = StockPoint(name="Biomed store", code="BMS", markup_percent=D("10"))
    part = Part(code="O2-CELL", name="Oxygen cell", standard_cost=D("2000"))
    db.session.add_all([sp, part])
    db.session.flush()
    return {"mk": mk, "model": model, "sp": sp, "part": part, "u": world["users"]}


# ----------------------------------------------------------------------------- components

def test_install_remove_and_loops(db, kit):
    vent, sensor, probe = kit["mk"]("Vent"), kit["mk"]("Flow sensor"), kit["mk"]("Probe")
    h.set_parent(sensor, vent, note="Fitted at commissioning")
    h.set_parent(probe, sensor)
    assert sensor.parent_id == vent.id and [c.id for c in vent.components] == [sensor.id]
    assert {a.id for a in h.descendants(vent)} == {sensor.id, probe.id}
    assert [a.id for a in h.ancestors(probe)] == [sensor.id, vent.id]
    with pytest.raises(RuleError, match="loop"):
        h.set_parent(vent, probe)
    with pytest.raises(RuleError):
        h.set_parent(vent, vent)
    with pytest.raises(RuleError, match="Already"):
        h.set_parent(sensor, vent)
    h.set_parent(sensor, None, note="Sent for repair")
    assert sensor.parent_id is None
    assert "Component" in vent.events.first().note or "removed" in vent.events.first().note


def test_component_calibration_holds_safety_critical_parent(db, kit):
    vent, sensor = kit["mk"]("Vent 2", "High"), kit["mk"]("O2 sensor", "Low")
    h.set_parent(sensor, vent)
    db.session.add(MaintenancePlan(name="Sensor cal", plan_type="calibration", asset_id=sensor.id, frequency_value=6,
                                   frequency_unit="months", start_date=today_local() - timedelta(days=3),
                                   checklist=["Two-point check"]))
    db.session.flush()
    pm.generate()  # sensor overdue: the sensor itself is not safety-critical, the ventilator is
    assert sensor.status == AssetStatus.IN_USE.value
    assert vent.status == AssetStatus.ON_HOLD.value
    assert "component" in cal.blocked_reason(vent)


# ----------------------------------------------------------------------------- BOM and documents

def test_bom_model_and_asset_lines(db, kit):
    a = kit["mk"]("Vent 3", model_id=kit["model"].id)
    h.add_bom(part_id=kit["part"].id, qty="2", model_id=kit["model"].id, note="Every 12 months")
    with pytest.raises(RuleError, match="already"):
        h.add_bom(part_id=kit["part"].id, qty="1", model_id=kit["model"].id)
    with pytest.raises(RuleError):
        h.add_bom(part_id=kit["part"].id, qty="0", asset_id=a.id)
    with pytest.raises(RuleError):
        h.add_bom(part_id=kit["part"].id, qty="1")
    stock.receive(kit["part"], kit["sp"], D("3"), unit_cost=D("2000"))
    rows = h.bom_for(a)
    assert len(rows) == 1 and rows[0]["scope"] == "model" and rows[0]["on_hand"] == D("3")


def test_document_links_and_revisions(db, kit):
    a = kit["mk"]("Vent 4", model_id=kit["model"].id)
    with pytest.raises(RuleError):
        h.add_document(kind="manual", title="Service manual", url="javascript:alert(1)", model_id=kit["model"].id)
    with pytest.raises(RuleError):
        h.add_document(kind="manual", title="Service manual", url="ftp://dms/x", model_id=kit["model"].id)
    d1 = h.add_document(kind="manual", title="Service manual", url="https://dms.local/doc/1", revision="A",
                        model_id=kit["model"].id)
    d2 = h.add_document(kind="manual", title="service MANUAL", url="https://dms.local/doc/2", revision="B",
                        model_id=kit["model"].id)
    sop = h.add_document(kind="sop", title="Cleaning SOP", url="http://dms.local/sop/7", asset_id=a.id)
    assert d1.superseded_by_id == d2.id
    assert {d.id for d in h.documents_for(a)} == {d2.id, sop.id}
    h.retire_document(sop)
    assert {d.id for d in h.documents_for(a)} == {d2.id}
    assert len(h.documents_for(a, include_old=True)) == 3


# ----------------------------------------------------------------------------- TCO

def test_tco_components(db, kit, world):
    from app.models import Setting
    db.session.add(Setting(key="labour_rate_per_hour", value="600"))
    u = kit["u"]
    a = kit["mk"]("Vent 5", cost="250000")
    t = tk.create(a, problem="Fan noise", priority="medium", user_id=u[Role.PLANNER].id)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    stock.receive(kit["part"], kit["sp"], D("2"), unit_cost=D("2000"))
    stock.issue(kit["part"], kit["sp"], D("1"), ticket=t)
    tk.resolve(t, work_done="Replaced fan", parts=None, cost="1500", user_id=u[Role.BIOMED].id, labour_minutes="90")
    sup = Supplier(name="Acme Service")
    db.session.add(sup)
    db.session.flush()
    db.session.add(Contract(number="AMC-1", contract_type="AMC", supplier_id=sup.id, start_date=today_local(),
                            end_date=today_local() + timedelta(days=365), value=D("20000"), visits_per_year=2,
                            assets=[a, kit["mk"]("Vent 6")]))
    db.session.flush()
    d = tco_svc.tco([a.id])[a.id]
    assert d["capital"] == D("250000.00") and d["labour"] == D("900.00") and d["spares"] == D("2000.00")
    assert d["external"] == D("1500.00") and d["amc"] == D("10000.00") and d["salvage"] == D("0.00")
    assert d["total"] == D("264400.00")
    with pytest.raises(RuleError):
        tk.resolve(tk.create(a, problem="Again noisy", priority="medium", user_id=u[Role.PLANNER].id),
                   work_done="x" * 5, parts=None, cost=None, user_id=u[Role.BIOMED].id, labour_minutes="-5")


def test_kpis(db, kit):
    u = kit["u"]
    a, b = kit["mk"]("Pump 1"), kit["mk"]("Pump 2")
    t = tk.create(a, problem="Occlusion alarm", priority="medium", user_id=u[Role.PLANNER].id)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.start(t)
    t.started_at = utcnow() - timedelta(hours=3)
    tk.resolve(t, work_done="Cleaned sensor", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    k = tco_svc.kpis([a.id, b.id])
    assert k["failures"] == 1 and k["assets"] == 2
    assert k["mttr_minutes"] >= 179 and k["mtbf_hours"] > 17000
    assert k["pm_compliance"] is None and k["stockout_rate"] is None


# ----------------------------------------------------------------------------- reports and HTTP

def test_reports_registered_and_run(as_role, db, kit):
    a = kit["mk"]("Vent 7", model_id=kit["model"].id)
    db.session.commit()
    for key in ("kpi", "tco", "tco_class", "chargeback"):
        assert key in reports.REPORTS
    c = as_role(Role.FINANCE)
    for key in ("tco", "tco_class", "chargeback", "kpi"):
        r = c.get(f"/reports/{key}")
        assert r.status_code == 200, key
    assert b"Vent 7" in c.get("/reports/tco").data
    assert as_role(Role.BIOMED).get("/reports/tco").status_code == 403


def test_http_structure(as_role, db, kit):
    vent, sensor = kit["mk"]("Vent 8", model_id=kit["model"].id), kit["mk"]("Sensor 8")
    db.session.commit()
    c = as_role(Role.BIOMED)
    r = c.post(f"/assets/{sensor.id}/structure/install", data={"parent_tag": vent.tag, "note": "fitted"})
    assert r.status_code == 302
    db.session.refresh(sensor)
    assert sensor.parent_id == vent.id
    page = c.get(f"/assets/{vent.id}")
    assert b"Assembly" in page.data and sensor.tag.encode() in page.data
    r = c.post(f"/assets/{vent.id}/structure/doc_add", data={"kind": "manual", "title": "Service manual",
                                                            "url": "https://dms.local/1", "revision": "C",
                                                            "scope": "model"})
    assert r.status_code == 302 and db.session.query(DocumentLink).filter_by(model_id=kit["model"].id).count() == 1
    r = c.post(f"/assets/{vent.id}/structure/bom_add", data={"part_id": kit["part"].id, "qty": "1", "scope": "model"})
    assert r.status_code == 302
    page = c.get(f"/assets/{vent.id}")
    assert b"Recommended spares" in page.data and b"Service manual" in page.data
    assert as_role(Role.STAFF).post(f"/assets/{vent.id}/structure/doc_add",
                                    data={"kind": "manual", "title": "x", "url": "https://x"}).status_code == 403
