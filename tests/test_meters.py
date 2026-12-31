"""EAMS FRS slice 5a: meter readings, meter / whichever-first PM (FR-4.1), photo-mandatory steps (FR-4.2)."""
from __future__ import annotations

import io
from datetime import timedelta
from decimal import Decimal

import pytest

from app.models import MaintenancePlan, MeterReading, Role, WorkOrder
from app.models.mixins import utcnow
from app.services import meters
from app.services import pm
from app.services.assets import create as create_asset
from app.services.common import RuleError
from app.utils import today_local

JPEG = b"\xff\xd8\xff\xe0" + b"0" * 64


@pytest.fixture()
def asset(db, world):
    a = create_asset({"name": "DG set", "category_id": world["med"].id, "serial_no": "DG-1",
                      "department_id": world["icu"].id, "location_id": world["ward"].id}, user_id=None,
                     fields=["name", "category_id", "serial_no", "department_id", "location_id"])[0]
    db.session.flush()
    return a


def _read(a, value, days_ago=0, **kw):
    return meters.record(a, "hours", value, user_id=None, at=utcnow() - timedelta(days=days_ago), **kw)


def _plan(db, a, *, trigger="meter", interval="500", freq=None, start=-60, checklist=("Oil change",)):
    p = MaintenancePlan(name="Service", plan_type="pm", asset_id=a.id, trigger=trigger, meter="hours",
                        meter_interval=Decimal(interval), frequency_value=freq, frequency_unit="months",
                        start_date=today_local() + timedelta(days=start), checklist=list(checklist))
    db.session.add(p)
    db.session.flush()
    return p


def _open(db, p):
    return db.session.query(WorkOrder).filter_by(plan_id=p.id, status="open").one_or_none()


def test_readings_rules(db, asset):
    _read(asset, "100", 10)
    with pytest.raises(RuleError, match="Lower than"):
        _read(asset, "90")
    with pytest.raises(RuleError):
        _read(asset, "90", reset=True)                     # reset needs a reason
    _read(asset, "5", reset=True, note="Hour meter replaced")
    with pytest.raises(RuleError):
        meters.record(asset, "furlongs", "1", user_id=None)
    with pytest.raises(RuleError):
        meters.record(asset, "hours", "x", user_id=None)
    with pytest.raises(RuleError, match="future"):
        meters.record(asset, "hours", "10", user_id=None, at=utcnow() + timedelta(days=1))
    assert meters.current(asset, "hours") == Decimal("5.00")


def test_usage_rate(db, asset):
    _read(asset, "100", 30)
    _read(asset, "400", 0)
    assert round(meters.rate_per_day(asset, "hours")) == 10


def test_meter_plan_generates_when_due_and_pulls_forward(db, asset):
    _read(asset, "1000", 60)
    _read(asset, "1100", 1)  # ~1.7 h/day: 1500 h is months away
    p = _plan(db, asset)
    pm.generate()
    assert _open(db, p) is None
    _read(asset, "1460")      # within 10% of the 1500 h due reading
    pm.generate()
    wo = _open(db, p)
    assert wo is not None and wo.due_meter == Decimal("1500.00") and wo.due_reason == "meter"
    assert today_local() < wo.due_date <= today_local() + timedelta(days=30)
    _read(asset, "1510")
    pm.generate()
    assert wo.due_date == today_local()


def test_meter_completion_sets_next_baseline(db, asset):
    _read(asset, "1000", 60)
    _read(asset, "1495", 1)
    p = _plan(db, asset)
    pm.generate()
    wo = _open(db, p)
    with pytest.raises(RuleError):
        pm.complete(wo, results={"Oil change": "pass"}, certificate_no=None, engineer_name="E",
                    completed_on=today_local(), notes=None, user_id=None)
    with pytest.raises(RuleError, match="Lower"):
        pm.complete(wo, results={"Oil change": "pass"}, certificate_no=None, engineer_name="E",
                    completed_on=today_local(), notes=None, user_id=None, meter_value="1400")
    pm.complete(wo, results={"Oil change": "pass"}, certificate_no=None, engineer_name="E",
                completed_on=today_local(), notes=None, user_id=None, meter_value="1502")
    assert wo.meter_at_completion == Decimal("1502.00")
    assert db.session.query(MeterReading).filter_by(work_order_id=wo.id).one().value == Decimal("1502.00")
    assert "at 2002 hours" in pm.next_due_label(wo)
    assert _open(db, p) is None  # next due at 2002 h: far away at this usage


def test_whichever_first(db, asset):
    _read(asset, "0", 20)
    _read(asset, "80", 0)     # 4 h/day
    p = _plan(db, asset, trigger="either", interval="20", freq=6, start=200)  # meter counts from today's 80 h
    pm.generate()
    wo = _open(db, p)
    assert wo is not None and wo.due_reason == "meter" and wo.due_date <= today_local() + timedelta(days=6)
    assert "whichever first" in p.frequency_label
    # Calendar comes first when the meter barely moves
    p2 = _plan(db, asset, trigger="either", interval="100000", freq=1, start=10)
    pm.generate()
    w2 = _open(db, p2)
    assert w2.due_reason == "calendar" and w2.due_date == today_local() + timedelta(days=10)


def test_meter_plan_without_readings_waits(db, asset):
    p = _plan(db, asset)
    pm.generate()
    assert _open(db, p) is None


def test_photo_mandatory_steps(db, asset):
    p = MaintenancePlan(name="Visual", plan_type="pm", asset_id=asset.id, frequency_value=3, frequency_unit="months",
                        start_date=today_local(), checklist=["[photo] Panel condition", "Clean filters"])
    db.session.add(p)
    db.session.flush()
    pm.generate()
    wo = _open(db, p)
    assert pm.needs_photo(wo.plan.checklist[0]) and pm.step_label(wo.plan.checklist[0]) == "Panel condition"
    with pytest.raises(RuleError, match="photo"):
        pm.complete(wo, results={"[photo] Panel condition": "pass", "Clean filters": "pass"}, certificate_no=None,
                    engineer_name="E", completed_on=today_local(), notes=None, user_id=None)
    pm.complete(wo, results={"[photo] Panel condition": "pass", "Clean filters": "pass"}, certificate_no=None,
                engineer_name="E", completed_on=today_local(), notes=None, user_id=None,
                photos={"[photo] Panel condition"})
    assert wo.status == "done"


def test_http_meters_and_photo(as_role, db, asset, world):
    p = MaintenancePlan(name="Visual", plan_type="pm", asset_id=asset.id, frequency_value=3, frequency_unit="months",
                        start_date=today_local(), checklist=["[photo] Panel condition"])
    db.session.add(p)
    db.session.flush()
    pm.generate()
    db.session.commit()
    c = as_role(Role.STAFF)  # operators log hours in their department
    assert c.get(f"/assets/{asset.id}/meters").status_code == 200
    assert c.post(f"/assets/{asset.id}/meters", data={"meter": "hours", "value": "120"}).status_code == 302
    assert meters.current(asset, "hours") == Decimal("120.00")
    assert b"Meters" in c.get(f"/assets/{asset.id}").data
    assert as_role(Role.AUDITOR).post(f"/assets/{asset.id}/meters", data={"meter": "hours", "value": "130"}).status_code == 403
    c = as_role(Role.BIOMED)
    wo = _open(db, p)
    page = c.get(f"/pm/work-orders/{wo.id}")
    assert b"Photo proof (required)" in page.data
    r = c.post(f"/pm/work-orders/{wo.id}", data={"r0": "pass", "completed_on": today_local().isoformat()})
    db.session.refresh(wo)
    assert wo.status == "open"
    r = c.post(f"/pm/work-orders/{wo.id}", data={"r0": "pass", "completed_on": today_local().isoformat(),
                                                 "p0": (io.BytesIO(JPEG), "panel.jpg")},
               content_type="multipart/form-data")
    assert r.status_code == 302
    db.session.refresh(wo)
    assert wo.status == "done"
    c = as_role(Role.ADMIN)
    r = c.post("/pm/plans/new", data={"name": "DG 250h", "plan_type": "pm", "target": "asset", "asset_tag": asset.tag,
                                      "trigger": "meter", "meter": "hours", "meter_interval": "250",
                                      "checklist": "Oil", "start_date": today_local().isoformat()})
    assert r.status_code == 302
    plan = db.session.query(MaintenancePlan).filter_by(name="DG 250h").one()
    assert plan.frequency_value is None and plan.meter_interval == Decimal("250.00")
    assert c.get("/pm/plans").status_code == 200
