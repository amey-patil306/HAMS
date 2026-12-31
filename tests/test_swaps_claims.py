"""EAMS FRS slice 6: calibration / repair swaps (FR-3.2), warranty & AMC claims and vendor scorecard
(FR-5.3), Idle / Standby status."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D

import pytest

from app.models import AssetStatus, Contract, MaintenancePlan, Role, ServiceClaim, Supplier
from app.models.mixins import utcnow
from app.services import claims as cl
from app.services import pm
from app.services import swaps as sw
from app.services.assets import change_status
from app.services.assets import create as create_asset
from app.services.common import RuleError
from app.utils import today_local


@pytest.fixture()
def kit(db, world):
    sup = Supplier(name="Acme Medical")
    db.session.add(sup)
    db.session.flush()

    def mk(name, *, dept=True, crit="Medium", warranty_days=None, category=None):
        data = {"name": name, "category_id": (category or world["med"]).id, "serial_no": f"S-{name}", "criticality": crit,
                "supplier_id": sup.id}
        fields = ["name", "category_id", "serial_no", "criticality", "supplier_id"]
        if dept:
            data.update(department_id=world["icu"].id, location_id=world["ward"].id)
            fields += ["department_id", "location_id"]
        else:
            data.update(location_id=world["store"].id)
            fields += ["location_id"]
        if warranty_days is not None:
            data.update(warranty_start=today_local() - timedelta(days=10),
                        warranty_end=today_local() + timedelta(days=warranty_days))
            fields += ["warranty_start", "warranty_end"]
        a = create_asset(data, user_id=None, fields=fields)[0]
        db.session.flush()
        return a
    return {"mk": mk, "sup": sup, "u": world["users"], "w": world}


# ----------------------------------------------------------------------------- swaps

def test_swap_and_restore(db, kit):
    w = kit["w"]
    primary, spare = kit["mk"]("Pump P"), kit["mk"]("Pump S", dept=False)
    assert spare.status == AssetStatus.IN_STORE.value
    s = sw.start(primary, spare, reason="calibration", due_back=today_local() + timedelta(days=5), user_id=None)
    assert (spare.department_id, spare.location_id) == (w["icu"].id, w["ward"].id)
    assert spare.status == AssetStatus.IN_USE.value
    assert primary.location_id == w["store"].id and primary.status == AssetStatus.IN_STORE.value
    assert sw.active_for(primary) is s and sw.active_for(spare) is s
    with pytest.raises(RuleError, match="already part"):
        sw.start(primary, kit["mk"]("Pump T", dept=False), reason="repair", due_back=today_local() + timedelta(days=2),
                 user_id=None)
    sw.restore(s, user_id=None, note="Calibrated")
    assert (primary.department_id, primary.location_id) == (w["icu"].id, w["ward"].id)
    assert primary.status == AssetStatus.IN_USE.value
    assert spare.location_id == w["store"].id and spare.status == AssetStatus.IN_STORE.value
    assert s.status == "restored"
    with pytest.raises(RuleError):
        sw.restore(s, user_id=None)


def test_swap_rules(db, kit):
    w = kit["w"]
    primary = kit["mk"]("Vent P")
    other_kind = kit["mk"]("Laptop", dept=False, category=w["it"])
    with pytest.raises(RuleError, match="same kind"):
        sw.start(primary, other_kind, reason="repair", due_back=today_local() + timedelta(days=3), user_id=None)
    spare = kit["mk"]("Vent S", dept=False)
    with pytest.raises(RuleError, match="due-back"):
        sw.start(primary, spare, reason="repair", due_back=today_local(), user_id=None)
    with pytest.raises(RuleError):
        sw.start(primary, primary, reason="repair", due_back=today_local() + timedelta(days=3), user_id=None)
    change_status(spare, "out_of_service", note="cracked housing")
    with pytest.raises(RuleError, match="cannot be used"):
        sw.start(primary, spare, reason="repair", due_back=today_local() + timedelta(days=3), user_id=None)


def test_restore_waits_for_primary_and_calibration(db, kit):
    primary, spare = kit["mk"]("Mon P", crit="High"), kit["mk"]("Mon S", dept=False)
    s = sw.start(primary, spare, reason="repair", due_back=today_local() + timedelta(days=3), user_id=None)
    change_status(primary, "send_maintenance", note="board repair")
    with pytest.raises(RuleError, match="under maintenance"):
        sw.restore(s, user_id=None)
    change_status(primary, "return_maintenance", note="fixed")
    db.session.add(MaintenancePlan(name="Cal", plan_type="calibration", asset_id=primary.id, frequency_value=6,
                                   frequency_unit="months", start_date=today_local() - timedelta(days=2),
                                   checklist=["Check"]))
    db.session.flush()
    pm.generate()  # safety-critical primary now overdue: held, cannot return
    with pytest.raises(RuleError):
        sw.restore(s, user_id=None)


def test_standin_candidates_and_overdue(db, kit):
    primary = kit["mk"]("Syr P")
    free, busy = kit["mk"]("Syr F", dept=False), kit["mk"]("Syr B", dept=False)
    other = kit["mk"]("Other P")
    s = sw.start(other, busy, reason="pm", due_back=today_local() + timedelta(days=1), user_id=None)
    ids = [a.id for a in sw.standin_candidates(primary)]
    assert free.id in ids and busy.id not in ids and other.id not in ids
    s.due_back = today_local() - timedelta(days=1)
    assert sw.overdue() == [s]


# ----------------------------------------------------------------------------- idle

def test_idle_status(db, kit):
    a = kit["mk"]("DG standby")
    change_status(a, "mark_idle", note="Standby unit")
    assert a.status == AssetStatus.IDLE.value
    change_status(a, "end_idle", note="Back in use")
    assert a.status == AssetStatus.IN_USE.value


# ----------------------------------------------------------------------------- claims

def test_warranty_claim_lifecycle(db, kit):
    u = kit["u"]
    a = kit["mk"]("Analyser", warranty_days=100)
    assert [c[0] for c in cl.coverage(a)] == ["warranty"]
    c = cl.log(a, basis="warranty", description="Display dead", user_id=u[Role.BIOMED].id, amount_claimed="12000")
    assert c.supplier_id == kit["sup"].id and c.status == "open" and c.response_met is None
    with pytest.raises(RuleError):
        cl.close(c)
    cl.attend(c, vendor_reference="ACME-77")
    with pytest.raises(RuleError):
        cl.attend(c)
    cl.resolve(c, recovered="12000", note="Display replaced free")
    cl.close(c)
    assert c.status == "closed" and c.amount_recovered == D("12000.00")


def test_claim_coverage_rules(db, kit):
    a = kit["mk"]("Old pump", warranty_days=-1)
    with pytest.raises(RuleError, match="warranty"):
        cl.log(a, basis="warranty", description="Leaking seal", user_id=None)
    k = Contract(number="AMC-9", contract_type="AMC", supplier_id=kit["sup"].id, start_date=today_local() - timedelta(days=30),
                 end_date=today_local() + timedelta(days=300), value=D("10000"), visits_per_year=4, response_hours=6,
                 assets=[a])
    other = Contract(number="AMC-10", contract_type="AMC", supplier_id=kit["sup"].id,
                     start_date=today_local() - timedelta(days=30), end_date=today_local() + timedelta(days=300))
    db.session.add_all([k, other])
    db.session.flush()
    assert [c[1] for c in cl.coverage(a)] == [k.id]
    with pytest.raises(RuleError, match="does not cover"):
        cl.log(a, basis="contract", contract_id=other.id, description="Leaking seal", user_id=None)
    c = cl.log(a, basis="contract", contract_id=k.id, description="Leaking seal", user_id=None)
    c.logged_at = utcnow() - timedelta(hours=8)
    assert c.response_met is False  # 6 h passed without attendance
    cl.reject(c, note="Seal damage not covered (misuse)")
    assert c.status == "rejected"
    with pytest.raises(RuleError):
        cl.close(c)


def test_scorecard(db, kit):
    a = kit["mk"]("Vent C")
    k = Contract(number="CMC-1", contract_type="CMC", supplier_id=kit["sup"].id, start_date=today_local() - timedelta(days=200),
                 end_date=today_local() + timedelta(days=165), value=D("50000"), visits_per_year=4, response_hours=4,
                 assets=[a])
    db.session.add(k)
    db.session.flush()
    fast = cl.log(a, basis="contract", contract_id=k.id, description="Alarm fault", user_id=None)
    fast.logged_at = utcnow() - timedelta(hours=10)
    cl.attend(fast, at=utcnow() - timedelta(hours=8))           # 2 h: met
    slow = cl.log(a, basis="contract", contract_id=k.id, description="Blower noise", user_id=None)
    slow.logged_at = utcnow() - timedelta(hours=12)
    cl.attend(slow, at=utcnow() - timedelta(hours=2))           # 10 h: missed
    cl.reject(slow, note="Wear and tear excluded")
    row = next(r for r in cl.scorecard() if r["supplier"].id == kit["sup"].id)
    assert row["claims"] == 2 and row["sla_met_pct"] == 50.0 and row["avg_response_h"] == 6.0
    assert row["rejected_pct"] == 100.0 and row["visits_expected"] == 2 and row["visits_done"] == 0


# ----------------------------------------------------------------------------- HTTP

def test_http_swaps_claims(as_role, db, kit):
    primary, spare = kit["mk"]("Pump H"), kit["mk"]("Pump HS", dept=False)
    a = kit["mk"]("Monitor W", warranty_days=50)
    db.session.commit()
    c = as_role(Role.BIOMED)
    page = c.get(f"/assets/{primary.id}/swap")
    assert page.status_code == 200 and spare.tag.encode() in page.data
    r = c.post(f"/assets/{primary.id}/swap", data={"standin_id": spare.id, "reason": "calibration",
                                                  "due_back": (today_local() + timedelta(days=4)).isoformat()})
    assert r.status_code == 302
    assert b"standing in" in c.get(f"/assets/{primary.id}").data
    assert c.get("/swaps").status_code == 200
    s = sw.active_for(primary)
    assert c.post(f"/swaps/{s.id}/restore").status_code == 302
    db.session.refresh(s)
    assert s.status == "restored"
    r = c.post(f"/assets/{a.id}/claim", data={"cover": "warranty:", "description": "No display at power on"})
    assert r.status_code == 302
    claim = db.session.query(ServiceClaim).one()
    assert c.post(f"/claims/{claim.id}", data={"action": "attend"}).status_code == 302
    assert c.get(f"/claims/{claim.id}").status_code == 200
    assert c.get("/claims?show=all").status_code == 200
    assert c.get("/vendors/scorecard").status_code == 200
    assert c.get("/alerts").status_code == 200
    staff = as_role(Role.STAFF)
    assert staff.post(f"/assets/{a.id}/claim", data={"cover": "warranty:", "description": "x" * 10}).status_code == 403
    assert staff.post(f"/swaps/{s.id}/restore").status_code == 403


def test_standin_must_be_same_model_when_no_subcategory(db, kit):
    from app.models import AssetModel, Make
    make = Make(name="BreathCo")
    db.session.add(make)
    db.session.flush()
    vent = AssetModel(name="V-1", make_id=make.id, category_id=kit["w"]["med"].id)
    mon = AssetModel(name="M-1", make_id=make.id, category_id=kit["w"]["med"].id)
    db.session.add_all([vent, mon])
    db.session.flush()
    primary, same, other = kit["mk"]("Vent A"), kit["mk"]("Vent B", dept=False), kit["mk"]("Monitor", dept=False)
    primary.model_id, same.model_id, other.model_id = vent.id, vent.id, mon.id
    ids = [a.id for a in sw.standin_candidates(primary)]
    assert same.id in ids and other.id not in ids
    with pytest.raises(RuleError, match="same kind"):
        sw.start(primary, other, reason="repair", due_back=today_local() + timedelta(days=3), user_id=None)
    sw.start(primary, same, reason="repair", due_back=today_local() + timedelta(days=3), user_id=None)
