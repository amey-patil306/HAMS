"""Phase 3: transfers, verification, disposal, attachments, depreciation, alerts, reports."""
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models import Asset, AssetStatus, Attachment, Department, Location, Role
from app.services import assets as asset_svc
from app.services import control as ctl
from app.services import depreciation as dep
from app.services.common import RuleError
from app.utils import today_local

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


@pytest.fixture()
def ward2(world, db):
    er = Department(name="Emergency")
    db.session.add(er)
    db.session.flush()
    loc = Location(building="Main Building", floor="G", ward="Triage", department=er)
    db.session.add(loc)
    db.session.commit()
    return {"er": er, "loc": loc}


def _asset(world, db, **kw):
    data = {"name": "Monitor", "category_id": world["med"].id, "serial_no": kw.pop("serial", "S1"),
            "location_id": world["ward"].id}
    data.update(kw)
    a, _ = asset_svc.create(data, user_id=None)
    db.session.commit()
    return a


def test_transfer_in_transit_until_accepted(world, db, ward2):
    a = _asset(world, db)
    store, icu_head = world["users"][Role.STORE], world["users"][Role.INCHARGE]
    t = ctl.request_transfer(a, to_department_id=ward2["er"].id, to_location_id=ward2["loc"].id, reason="Surge",
                             receiver_name=None, is_loan=False, return_due=None, user_id=store.id)
    assert a.status == AssetStatus.IN_TRANSIT.value
    with pytest.raises(RuleError):  # ICU in-charge is not the receiving department
        ctl.decide(t, user=icu_head, accept=True, note=None)
    with pytest.raises(RuleError):  # requester cannot accept their own request
        ctl.decide(t, user=store, accept=True, note=None)
    ctl.decide(t, user=world["users"][Role.ADMIN], accept=True, note=None)
    assert a.department_id == ward2["er"].id and a.status == AssetStatus.IN_USE.value


def test_rejected_transfer_restores_status(world, db, ward2):
    a = _asset(world, db)
    t = ctl.request_transfer(a, to_department_id=ward2["er"].id, to_location_id=None, reason="Surge",
                             receiver_name=None, is_loan=True, return_due=today_local() + timedelta(days=3),
                             user_id=world["users"][Role.STORE].id)
    with pytest.raises(RuleError):
        ctl.decide(t, user=world["users"][Role.ADMIN], accept=False, note="")
    ctl.decide(t, user=world["users"][Role.ADMIN], accept=False, note="Not needed")
    assert a.status == AssetStatus.IN_USE.value and a.department_id == world["icu"].id


def test_verification_found_missing_elsewhere_and_freeze(world, db, ward2):
    a1 = _asset(world, db, serial="A1")
    a2 = _asset(world, db, serial="A2")
    other = _asset(world, db, serial="B1", location_id=ward2["loc"].id)
    staff = world["users"][Role.STAFF]
    v = ctl.start_verification(department_id=world["icu"].id, location_id=None, user_id=staff.id)
    assert ctl.record_scan(v, a1.tag, user_id=staff.id)[1] == "found"
    assert ctl.record_scan(v, a1.tag, user_id=staff.id)[1] == "already"
    assert ctl.record_scan(v, other.tag, user_id=staff.id)[1] == "elsewhere"
    db.session.flush()
    r = ctl.verification_result(v)
    assert [x["tag"] for x in r["not_found"]] == [a2.tag]
    ctl.sign_off(v, user=world["users"][Role.INCHARGE], remarks="OK")
    with pytest.raises(RuleError):
        ctl.record_scan(v, a2.tag, user_id=staff.id)
    assert v.frozen_result["not_found"][0]["tag"] == a2.tag


def test_disposal_two_people_finance_limit_certificate(app, world, db):
    a = _asset(world, db, cost="900000", purchase_date=(today_local() - timedelta(days=400)).isoformat())
    biomed, store, fin = world["users"][Role.BIOMED], world["users"][Role.STORE], world["users"][Role.FINANCE]
    d = ctl.request_disposal(a, reason="Beyond repair", assessment="Main board failed, obsolete", user_id=biomed.id)
    assert d.finance_required and d.book_value > Decimal("50000")
    with pytest.raises(RuleError):
        ctl.decide_disposal(d, user=biomed, approve=True, note=None)  # requester
    with pytest.raises(RuleError, match="Finance"):
        ctl.decide_disposal(d, user=store, approve=True, note=None)
    ctl.decide_disposal(d, user=fin, approve=True, note=None)
    assert a.status == AssetStatus.CONDEMNED.value
    with pytest.raises(RuleError, match="certificate"):
        ctl.complete_disposal(d, user=store, method="scrap", disposal_date=today_local(), value_realised="1000",
                              buyer=None, data_wipe_confirmed=False, data_wipe_note=None)
    db.session.add(Attachment(entity_type="disposal", entity_id=d.id, kind="certificate", filename="c.pdf",
                              stored_name="x.pdf", mime="application/pdf", size=10, sha256="0" * 64))
    db.session.flush()
    ctl.complete_disposal(d, user=store, method="scrap", disposal_date=today_local(), value_realised="1000",
                          buyer="Recycler", data_wipe_confirmed=False, data_wipe_note=None)
    assert a.status == AssetStatus.DISPOSED.value


def test_it_disposal_needs_data_wipe(world, db):
    a, _ = asset_svc.create({"name": "Laptop", "category_id": world["it"].id}, user_id=None)
    db.session.commit()
    d = ctl.request_disposal(a, reason="Dead laptop", assessment="Board failure", user_id=world["users"][Role.IT].id)
    ctl.decide_disposal(d, user=world["users"][Role.STORE], approve=True, note=None)
    db.session.add(Attachment(entity_type="disposal", entity_id=d.id, kind="certificate", filename="c.pdf",
                              stored_name="x.pdf", mime="application/pdf", size=10, sha256="0" * 64))
    with pytest.raises(RuleError, match="wiped"):
        ctl.complete_disposal(d, user=world["users"][Role.STORE], method="ewaste", disposal_date=today_local(),
                              value_realised="0", buyer=None, data_wipe_confirmed=False, data_wipe_note=None)


def test_attachment_type_checked_from_content_and_scoped(as_role, world, db, tmp_path, app):
    app.config["INSTANCE_DIR"] = str(tmp_path)
    a = _asset(world, db)
    c = as_role(Role.STORE)
    r = c.post("/attachments/upload", data={"entity_type": "asset", "entity_id": a.id, "kind": "invoice",
                                            "file": (io.BytesIO(b"MZ fake exe"), "invoice.pdf")},
               content_type="multipart/form-data")
    assert r.status_code == 302 and db.session.query(Attachment).count() == 0
    c.post("/attachments/upload", data={"entity_type": "asset", "entity_id": a.id, "kind": "invoice",
                                        "file": (io.BytesIO(PDF), "invoice.pdf")}, content_type="multipart/form-data")
    att = db.session.query(Attachment).one()
    assert att.mime == "application/pdf" and att.version == 1
    c.post("/attachments/upload", data={"entity_type": "asset", "entity_id": a.id, "kind": "invoice",
                                        "replaces_id": att.id, "file": (io.BytesIO(PDF + b" "), "invoice-v2.pdf")},
           content_type="multipart/form-data")
    new = db.session.query(Attachment).filter(Attachment.id != att.id).one()
    db.session.refresh(att)
    assert new.version == 2 and att.superseded_by_id == new.id
    assert c.get(f"/attachments/{new.id}").status_code == 200
    it = as_role(Role.IT)  # IT cannot see medical assets, nor their documents
    assert it.get(f"/attachments/{new.id}").status_code == 403


def test_depreciation_slm_and_year_close(world, db):
    world["med"].useful_life_years, world["med"].residual_percent = 10, 5
    a = _asset(world, db, cost="100000", purchase_date="2023-04-01")
    rows, closed = dep.fy_rows(2023)
    r = next(x for x in rows if x["tag"] == a.tag)
    assert not closed and r["additions"] == Decimal("100000.00")
    assert r["depreciation"] == pytest.approx(Decimal("9500"), abs=Decimal("30"))  # (cost - 5%) / 10
    t = dep.totals(rows)
    assert t["closing"] == t["opening"] + t["additions"] - t["depreciation"] - t["disposals"]
    dep.close_year(2023, user_id=world["users"][Role.FINANCE].id)
    db.session.flush()
    a.cost = Decimal("1")  # later edits must not change a closed year
    rows2, closed2 = dep.fy_rows(2023)
    assert closed2 and next(x for x in rows2 if x["tag"] == a.tag)["additions"] == Decimal("100000.00")
    with pytest.raises(RuleError):
        dep.close_year(dep.fy_of(today_local()), user_id=None)  # current year still open


def test_reports_respect_scope_and_export(as_role, world, db):
    _asset(world, db, cost="5000")
    it_asset, _ = asset_svc.create({"name": "Desktop", "category_id": world["it"].id}, user_id=None)
    db.session.commit()
    c = as_role(Role.IT)
    r = c.get("/reports/register")
    assert r.status_code == 200 and b"Desktop" in r.data and b"Monitor" not in r.data
    assert b"Total cost" not in r.data  # IT does not see finance fields
    assert c.get("/reports/depreciation").status_code == 403
    pdf = c.get("/reports/register?format=pdf")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")
    xl = c.get("/reports/register?format=xlsx")
    assert xl.status_code == 200 and xl.data[:2] == b"PK"


def test_alerts_warranty_and_acknowledge(as_role, world, db):
    a = _asset(world, db, warranty_end=(today_local() + timedelta(days=20)).isoformat())
    c = as_role(Role.STORE)
    r = c.get("/alerts")
    assert a.tag.encode() in r.data
    c.post("/alerts", data={"key": f"warranty:{a.id}:{a.warranty_end}"})
    assert a.tag.encode() not in c.get("/alerts").data


def test_dashboard_and_new_pages_render(as_role, world, db):
    c = as_role(Role.ADMIN)
    for url in ["/", "/tickets", "/pm", "/pm/plans", "/contracts", "/incidents", "/transfers", "/verification",
                "/disposals", "/alerts", "/reports", "/reports/pm", "/reports/breakdown", "/reports/depreciation"]:
        assert c.get(url).status_code == 200, url
