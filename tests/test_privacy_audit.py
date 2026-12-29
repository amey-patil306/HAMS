"""FR-24 audit trail and FR-25 privacy."""
from sqlalchemy import select

from app.models import Asset, AuditEntry, PrivacyRequest, Role, User
from app.services import assets as svc
from app.services import privacy
from app.utils import fmt_money


def test_erasure_covers_all_personal_fields(world, db):
    a, _ = svc.create({"name": "Laptop", "category_id": world["it"].id, "assigned_user": "Ravi Kumar",
                       "remarks": "Issued to Ravi Kumar for OPD"}, user_id=None)
    svc.move(a, department_id=world["icu"].id, location_id=None, person="ravi kumar")
    db.session.commit()
    hits = privacy.find("Ravi Kumar")
    assert {(h.table, h.field) for h in hits} == {("asset", "assigned_user"), ("asset", "remarks"), ("asset_event", "person")}
    n, notes = privacy.erase("Ravi Kumar")
    db.session.commit()
    assert n == 3 and not notes
    db.session.refresh(a)
    assert a.assigned_user == "[erased]" and a.remarks == "Issued to [erased] for OPD"
    assert privacy.find("Ravi Kumar") == []


def test_active_user_is_not_erased(world, db):
    n, notes = privacy.erase("Floor Staff Person")
    assert n == 0 and "disable it first" in notes[0]


def test_privacy_request_is_recorded(as_role, world, db):
    c = as_role(Role.ADMIN)
    c.post("/privacy/requests/new", data={"request_type": "erase", "requester_name": "HR", "subject_name": "Nobody Here"})
    pr = db.session.execute(select(PrivacyRequest)).scalar_one()
    c.post(f"/privacy/requests/{pr.id}", data={"action": "erase", "outcome": "verified ID"})
    db.session.refresh(pr)
    assert pr.status == "completed" and pr.handled_by_id == world["users"][Role.ADMIN].id
    assert db.session.execute(select(AuditEntry).where(AuditEntry.action == "privacy.erase")).scalar_one()


def test_privacy_notice_for_everyone(as_role):
    c = as_role(Role.STAFF)
    assert b"Your rights" in c.get("/privacy/").data
    assert c.get("/privacy/requests").status_code == 403


def test_password_hash_never_in_audit(world, db):
    u = world["users"][Role.STAFF]
    u.set_password("Another-pass-77", temporary=True)
    db.session.commit()
    for e in db.session.execute(select(AuditEntry).where(AuditEntry.entity_type == "app_user")).scalars():
        assert "password_hash" not in (e.changes or {})


def test_money_format():
    assert fmt_money("1234567.5") == "₹12,34,567.50"
    assert fmt_money(999) == "₹999.00"
