"""EAMS FRS slice 3: work-order lifecycle (FR-7.1), sign-offs (FR-7.3), SLA and escalation
(FR-4.4), symptom / failure codes and RCA (FR-4.3, 4.5), skill matrix (9.1)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.models import Category, FailureCode, Role, Setting, User
from app.models.mixins import utcnow
from app.services import sla
from app.services import tickets as tk
from app.services.assets import create as create_asset
from app.services.common import RuleError


@pytest.fixture()
def kit(db, world):
    u = world["users"]
    mk = lambda crit, name="Ventilator": create_asset(  # noqa: E731
        {"name": name, "category_id": world["med"].id, "serial_no": f"S-{name}-{crit}", "criticality": crit,
         "department_id": world["icu"].id}, user_id=None,
        fields=["name", "category_id", "serial_no", "criticality", "department_id"])[0]
    high, low = mk("High"), mk("Low", "Suction")
    eng2 = User(username="biomed2", full_name="Second Biomed", role=Role.BIOMED.value)
    eng2.set_password("Correct-horse-42", temporary=False)
    db.session.add(eng2)
    db.session.commit()
    return {"high": high, "low": low, "u": u, "eng2": eng2}


def _set(db, key, value):
    row = db.session.get(Setting, key)
    if row is None:
        db.session.add(Setting(key=key, value=value))
    else:
        row.value = value
    db.session.flush()


# ----------------------------------------------------------------------------- approval

def test_approval_rules(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Weak suction", priority="medium", user_id=u[Role.STAFF].id)
    assert t.status == "open" and t.approved_at is None
    with pytest.raises(RuleError):
        tk.approve(t, user=u[Role.BIOMED])              # technicians do not approve
    tk.approve(t, user=u[Role.INCHARGE])
    assert t.status == "approved" and t.approved_by_id == u[Role.INCHARGE].id
    t2 = tk.create(kit["low"], problem="Noisy pump", priority="low", user_id=u[Role.PLANNER].id)
    assert t2.status == "approved"                      # raised by an approver
    t3 = tk.create(kit["low"], problem="Failed PM check", priority="high", user_id=None, source="pm_fail")
    assert t3.status == "approved"                      # raised by the system


def test_reject_request(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Wants a new one", priority="low", user_id=u[Role.STAFF].id)
    with pytest.raises(RuleError):
        tk.reject(t, user=u[Role.INCHARGE], note="")
    tk.reject(t, user=u[Role.INCHARGE], note="Not a fault — user training")
    assert t.status == "closed" and kit["low"].status == "in_use"


def test_emergency_runs_before_approval_but_needs_it_to_close(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Patient on it, stopped", priority="critical", user_id=u[Role.STAFF].id)
    assert t.status == "open" and t.sla_tier == "High"
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.start(t)
    tk.resolve(t, work_done="Replaced fuse", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    assert tk.qa_required(t)                             # critical faults need QA (default "high")
    tk.qa_verify(t, user=u[Role.QA], passed=True)
    tk.confirm(t, user=u[Role.STAFF], satisfied=True)
    tk.close(t, user=u[Role.PLANNER])
    assert t.status == "closed" and t.approved_by_id == u[Role.PLANNER].id  # approved at closure


# ----------------------------------------------------------------------------- QA and sign-offs

def test_qa_segregation_and_rework(db, kit):
    u = kit["u"]
    t = tk.create(kit["high"], problem="Pressure alarm", priority="high", user_id=u[Role.PLANNER].id)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.resolve(t, work_done="Recalibrated sensor", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    with pytest.raises(RuleError):
        tk.qa_verify(t, user=u[Role.BIOMED], passed=True)          # no QA permission anyway
    admin = u[Role.ADMIN]
    t2 = tk.create(kit["high"], problem="Flow sensor drift", priority="high", user_id=u[Role.PLANNER].id)
    tk.assign(t2, engineer_id=admin.id, vendor=None)
    tk.resolve(t2, work_done="Swapped sensor", parts=None, cost=None, user_id=admin.id)
    with pytest.raises(RuleError, match="technician"):
        tk.qa_verify(t2, user=admin, passed=True)                   # admin did the work
    with pytest.raises(RuleError):
        tk.qa_verify(t, user=u[Role.QA], passed=False, note="")
    tk.qa_verify(t, user=u[Role.QA], passed=False, note="Alarm limits not re-tested")
    assert t.status == "in_progress" and t.resolved_at is None and kit["high"].status == "under_maintenance"


def test_close_rules(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Gauge cracked", priority="medium", user_id=u[Role.STAFF].id)
    tk.approve(t, user=u[Role.INCHARGE])
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.resolve(t, work_done="Replaced gauge", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    assert not tk.qa_required(t)
    with pytest.raises(RuleError, match="not confirmed"):
        tk.close(t, user=u[Role.PLANNER])
    tk.close(t, user=u[Role.PLANNER], note="Reporter on leave; checked on site")
    assert t.status == "closed"


def test_incharge_confirming_also_closes(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Wheel jammed", priority="low", user_id=u[Role.STAFF].id)
    tk.approve(t, user=u[Role.INCHARGE])
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.resolve(t, work_done="Freed wheel", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    tk.confirm(t, user=u[Role.INCHARGE], satisfied=True)   # custodian (their department) and supervisor
    assert t.status == "closed"


def test_qa_setting(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Cosmetic crack", priority="low", user_id=u[Role.PLANNER].id)
    _set(db, "qa_verification", "all")
    assert tk.qa_required(t)
    _set(db, "qa_verification", "none")
    t2 = tk.create(kit["high"], problem="Display flicker", priority="critical", user_id=u[Role.PLANNER].id)
    assert not tk.qa_required(t2)


def test_failure_mode_required_when_qa_needed_and_codes_exist(db, kit):
    u = kit["u"]
    fm = FailureCode(kind="failure_mode", code="ELEC-01", name="Power supply failure")
    db.session.add(fm)
    db.session.flush()
    t = tk.create(kit["high"], problem="Dead on power-up", priority="high", user_id=u[Role.PLANNER].id)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    with pytest.raises(RuleError, match="failure mode"):
        tk.resolve(t, work_done="Replaced PSU", parts=None, cost=None, user_id=u[Role.BIOMED].id)
    tk.resolve(t, work_done="Replaced PSU", parts=None, cost=None, user_id=u[Role.BIOMED].id, failure_mode_id=fm.id)
    assert t.failure_mode_id == fm.id


def test_rca_and_symptom(db, kit):
    u = kit["u"]
    sym = FailureCode(kind="symptom", code="NO-PWR", name="Will not switch on")
    cause = FailureCode(kind="cause", code="LIQ", name="Liquid ingress")
    db.session.add_all([sym, cause])
    db.session.flush()
    t = tk.create(kit["low"], problem="Does not switch on", priority="medium", user_id=u[Role.STAFF].id,
                  symptom_id=sym.id)
    assert t.symptom_id == sym.id
    with pytest.raises(RuleError):
        tk.create(kit["low"], problem="Does not switch on", priority="medium", user_id=None, symptom_id=cause.id)
    tk.save_rca(t, cause_id=cause.id, five_whys=["Fluid spilled", "No cover", "", "", ""],
                fishbone={"environment": "Bed-side IV stand above unit"}, capa_reference="CAPA-12")
    assert t.five_whys[:2] == ["Fluid spilled", "No cover"] and t.fishbone["environment"]
    assert t.capa_reference == "CAPA-12"


# ----------------------------------------------------------------------------- skills

def test_skill_matrix_blocks_unqualified(db, kit, world):
    u = kit["u"]
    world["med"].required_skills = ["Life support"]
    kit["eng2"].skills = ["Life support"]
    db.session.flush()
    t = tk.create(kit["high"], problem="Vent alarm", priority="high", user_id=u[Role.PLANNER].id)
    with pytest.raises(RuleError, match="Life support"):
        tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.assign(t, engineer_id=kit["eng2"].id, vendor=None)
    assert t.assigned_to_id == kit["eng2"].id
    assert [e.id for e in sla.qualified_engineers(t)] == [kit["eng2"].id]


# ----------------------------------------------------------------------------- SLA

def test_sla_deadlines_from_matrix_and_pause(db, kit):
    u = kit["u"]
    _set(db, "sla_matrix", "High: 15, 240\nMedium: 60, 600\nLow: 240, 2880")
    t = tk.create(kit["high"], problem="Alarm", priority="high", user_id=u[Role.PLANNER].id)
    assert t.sla_tier == "High"
    assert (t.response_due_at - t.opened_at) == timedelta(minutes=15)
    assert (t.resolve_due_at - t.opened_at) == timedelta(minutes=240)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    tk.start(t)
    tk.wait(t, "Sensor on order")
    assert sla.resolution_clock(t).state == "paused"
    t.waiting_since = utcnow() - timedelta(minutes=90)    # waited 1.5 h
    due_before = t.resolve_due_at
    tk.start(t)                                            # resume
    assert t.paused_minutes >= 90 and t.resolve_due_at - due_before >= timedelta(minutes=90)
    assert sla.response_clock(t).state == "met"


def test_sweep_auto_assigns_and_escalates(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Leaking", priority="medium", user_id=u[Role.PLANNER].id)  # approved
    later = t.response_due_at + timedelta(minutes=1)
    counts = sla.sweep(now=later)
    assert counts["assigned"] == 1 and t.assigned_to_id is not None and t.escalation_level == 1
    assert t.status == "assigned" and "auto-assigned" in t.work_done
    first = t.assigned_to_id
    # Resolution missed -> level 2; twice over -> level 3
    sla.sweep(now=t.resolve_due_at + timedelta(minutes=1))
    assert t.escalation_level == 2
    span = t.resolve_due_at - t.opened_at
    sla.sweep(now=t.resolve_due_at + span + timedelta(minutes=1))
    assert t.escalation_level == 3 and t.assigned_to_id == first


def test_sweep_reassigns_when_not_started(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Leaking", priority="medium", user_id=u[Role.PLANNER].id)
    tk.assign(t, engineer_id=u[Role.BIOMED].id, vendor=None)
    counts = sla.sweep(now=t.response_due_at + timedelta(minutes=1))
    assert counts["reassigned"] == 1 and t.assigned_to_id == kit["eng2"].id


def test_sweep_unapproved_only_alerts(db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Squeaks", priority="low", user_id=u[Role.STAFF].id)
    sla.sweep(now=t.response_due_at + timedelta(minutes=1))
    assert t.escalation_level == 1 and t.assigned_to_id is None and "approval" in t.work_done


# ----------------------------------------------------------------------------- HTTP

def test_http_lifecycle_screens(as_role, db, kit):
    u = kit["u"]
    t = tk.create(kit["low"], problem="Weak suction", priority="medium", user_id=u[Role.STAFF].id)
    db.session.commit()
    c = as_role(Role.STAFF)
    assert c.post(f"/tickets/{t.id}", data={"action": "approve"}).status_code == 403
    c = as_role(Role.INCHARGE)
    page = c.get(f"/tickets/{t.id}")
    assert page.status_code == 200 and b"Approve request" in page.data
    assert c.post(f"/tickets/{t.id}", data={"action": "approve"}).status_code == 302
    db.session.refresh(t)
    assert t.status == "approved"
    for show in ("approve", "close", "breached", "active"):
        assert c.get(f"/tickets?show={show}").status_code == 200
    c = as_role(Role.QA)
    assert c.get("/tickets?show=qa").status_code == 200
    c = as_role(Role.PLANNER)
    assert c.get("/alerts").status_code == 200
    assert c.post(f"/tickets/{t.id}", data={"action": "rca", "why1": "Filter blocked"}).status_code == 302
    db.session.refresh(t)
    assert t.five_whys == ["Filter blocked", "", "", "", ""]


def test_http_failure_codes_and_skills_admin(as_role, db, kit, world):
    c = as_role(Role.ADMIN)
    assert c.get("/masters/failure_code").status_code == 200
    r = c.post("/masters/failure_code/new", data={"kind": "symptom", "code": "ALM", "name": "Alarm sounding"})
    assert r.status_code == 302 and db.session.query(FailureCode).filter_by(code="ALM").one()
    r = c.post(f"/masters/category/{world['med'].id}/edit",
               data={"name": world["med"].name, "asset_class": "medical", "required_skills": ["Life support", "Bogus"]})
    assert r.status_code == 302
    db.session.refresh(world["med"])
    assert world["med"].required_skills == ["Life support"]
    assert b"Skills / certifications" in c.get(f"/admin/users/{kit['eng2'].id}/edit").data
    page = as_role(Role.STAFF).get(f"/assets/{kit['low'].id}/report-fault")
    assert b"What do you see?" in page.data
