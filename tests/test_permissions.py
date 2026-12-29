"""FR-03: the server checks role and department on every page, action and export."""
import pytest
from sqlalchemy import select

from app.models import Asset, AuditEntry, Role
from app.services import assets as svc


@pytest.fixture()
def assets(world, db):
    icu_pump, _ = svc.create({"name": "Infusion pump", "category_id": world["med"].id, "serial_no": "P1",
                              "location_id": world["ward"].id, "cost": "85000", "custodian": "Sister Mary"}, user_id=None)
    pc, _ = svc.create({"name": "Desktop", "category_id": world["it"].id, "department_id": world["it_dept"].id,
                        "cost": "40000"}, user_id=None)
    db.session.commit()
    return {"pump": icu_pump, "pc": pc}


ADMIN_PAGES = ["/admin/users", "/admin/settings", "/masters/department", "/imports/", "/audit/"]


@pytest.mark.parametrize("role", [Role.STAFF, Role.INCHARGE, Role.BIOMED, Role.IT, Role.FINANCE])
def test_restricted_pages_refused_and_audited(as_role, role, db):
    c = as_role(role)
    for url in ["/admin/users", "/masters/department", "/admin/settings"]:
        assert c.get(url).status_code == 403, url
    denied = db.session.execute(select(AuditEntry).where(AuditEntry.action == "access.denied")).scalars().all()
    assert len(denied) == 3
    assert denied[0].username == role.value and denied[0].context["path"] == "/admin/users"


def test_auditor_reads_audit_log_but_cannot_change_anything(as_role, assets):
    c = as_role(Role.AUDITOR)
    assert c.get("/audit/").status_code == 200
    assert c.get(f"/assets/{assets['pump'].id}").status_code == 200
    assert c.get(f"/assets/{assets['pump'].id}/edit").status_code == 403
    assert c.post(f"/assets/{assets['pump'].id}/move", data={"department_id": ""}).status_code == 403
    assert c.get("/assets/new").status_code == 403


def test_department_scope(as_role, assets, db):
    c = as_role(Role.INCHARGE)  # ICU only
    assert c.get(f"/assets/{assets['pump'].id}").status_code == 200
    assert c.get(f"/assets/{assets['pc'].id}").status_code == 403  # another department's asset
    r = c.get(f"/scan?q={assets['pc'].tag}")
    assert r.status_code == 403
    listing = c.get("/assets/").data
    assert assets["pump"].tag.encode() in listing and assets["pc"].tag.encode() not in listing
    denied = db.session.execute(select(AuditEntry).where(AuditEntry.action == "access.denied")).scalars().all()
    assert len(denied) == 2


def test_engineers_see_only_their_class(as_role, assets):
    c = as_role(Role.IT)
    assert c.get(f"/assets/{assets['pc'].id}").status_code == 200
    assert c.get(f"/assets/{assets['pump'].id}").status_code == 403
    c = as_role(Role.BIOMED)
    assert c.get(f"/assets/{assets['pump'].id}").status_code == 200
    assert c.get(f"/assets/{assets['pc'].id}").status_code == 403


def test_financial_data_hidden_from_engineers_and_in_exports(as_role, assets):
    c = as_role(Role.BIOMED)
    page = c.get(f"/assets/{assets['pump'].id}").data
    assert "85,000".encode() not in page and b"Cost" not in page
    export = c.get("/assets/export.csv").data.decode("utf-8-sig")
    assert "Cost" not in export.splitlines()[0]
    c = as_role(Role.FINANCE)
    assert "85,000".encode() in c.get(f"/assets/{assets['pump'].id}").data


def test_floor_staff_does_not_see_names_or_export(as_role, assets):
    c = as_role(Role.STAFF)
    assert b"Sister Mary" not in c.get(f"/assets/{assets['pump'].id}").data
    assert c.get("/assets/export.xlsx").status_code == 403


def test_finance_can_edit_cost_but_not_technical_fields(as_role, assets, db):
    c = as_role(Role.FINANCE)
    pump = assets["pump"]
    r = c.post(f"/assets/{pump.id}/edit", data={"version": pump.version, "cost": "90000", "serial_no": "HACKED"})
    assert r.status_code == 302
    db.session.refresh(pump)
    assert str(pump.cost) == "90000.00" and pump.serial_no == "P1"


def test_export_is_audited(as_role, assets, db):
    c = as_role(Role.STORE)
    r = c.get("/assets/export.xlsx?status=in_use")
    assert r.status_code == 200 and r.data[:2] == b"PK"
    e = db.session.execute(select(AuditEntry).where(AuditEntry.action == "export")).scalar_one()
    assert e.context["filters"] == {"status": "in_use"}


def test_status_action_permission_checked_on_server(as_role, assets):
    c = as_role(Role.STAFF)
    r = c.post(f"/assets/{assets['pump'].id}/status", data={"action": "out_of_service", "note": "test"})
    assert r.status_code == 403
