"""EAMS FRS slice 1: GRN (FR-2.1), CWIP (FR-2.2), commissioning gate (FR-2.3)."""
from __future__ import annotations

import io
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models import Asset, AssetStatus, Commissioning, Grn, Role, Supplier
from app.services import commissioning as com
from app.services import depreciation as dep
from app.services import grn as svc
from app.services.common import RuleError

D = Decimal
PDF = b"%PDF-1.4\n%test warranty card\n"


@pytest.fixture()
def supplier(db, world):
    s = Supplier(name="Medi Supplies")
    db.session.add(s)
    db.session.commit()
    return s


def header(supplier, **kw):
    h = {"supplier_id": supplier.id, "grn_date": date.today().isoformat(), "tax_mode": "exclusive",
         "freight": "", "installation": "", "invoice_number": "INV-9", "po_number": "PO-1"}
    h.update(kw)
    return h


def line(world, **kw):
    ln = {"kind": "asset", "description": "Infusion pump", "category_id": world["med"].id, "quantity": "1",
          "unit_price": "1000", "tax_percent": "12", "serials": "SN1"}
    ln.update(kw)
    return ln


def uid(world, role=Role.STORE):
    return world["users"][role].id


# ----------------------------------------------------------------------------- money

def test_split_always_adds_up():
    parts = svc.split(D("100.00"), [D(1)] * 3)
    assert parts == [D("33.34"), D("33.33"), D("33.33")] and sum(parts) == D("100.00")
    assert sum(svc.split(D("0.05"), [D(7), D(3), D(1)])) == D("0.05")
    assert svc.split(D("10"), [D(0), D(0)]) == [D("5.00"), D("5.00")]


def test_tax_exclusive_and_charges(db, world, supplier):
    g = svc.save_draft(None, header(supplier, freight="300", installation="0"), [
        line(world, quantity="3", unit_price="1000", tax_percent="12", serials="A\nB\nC"),
        line(world, kind="consumable", description="Tubing", category_id="", quantity="10", unit_price="100",
             tax_percent="12", serials=""),
    ], user_id=uid(world))
    c = svc.compute(g)
    a, b = c.lines
    assert (a.taxable, a.tax) == (D("3000.00"), D("360.00"))
    assert (b.taxable, b.tax) == (D("1000.00"), D("120.00"))
    assert (a.charges, b.charges) == (D("225.00"), D("75.00"))  # 3:1 by taxable value
    assert a.capital == D("3585.00")                            # GST capitalised (no ITC)
    assert a.unit_costs == [D("1195.00")] * 3
    assert c.grand_total == D("4780.00")
    assert c.capital_assets == D("3585.00")


def test_tax_inclusive_with_input_credit(db, world, supplier):
    g = svc.save_draft(None, header(supplier, tax_mode="inclusive", itc_claimable="1"),
                       [line(world, quantity="1", unit_price="1180", tax_percent="18")], user_id=uid(world))
    c = svc.compute(g).lines[0]
    assert (c.taxable, c.tax, c.total) == (D("1000.00"), D("180.00"), D("1180.00"))
    assert c.capital == D("1000.00")  # GST recoverable: not part of cost


def test_unit_costs_spread_paise(db, world, supplier):
    g = svc.save_draft(None, header(supplier), [line(world, quantity="3", unit_price="100", tax_percent="0",
                                                      serials="", )], user_id=uid(world))
    g.freight = D("0.01")
    c = svc.compute(g).lines[0]
    assert sum(c.unit_costs) == c.capital == D("300.01")


# ----------------------------------------------------------------------------- draft rules

def test_draft_validation(db, world, supplier):
    with pytest.raises(RuleError) as e:
        svc.save_draft(None, header(supplier), [line(world, quantity="2", serials="ONLY-ONE")], user_id=uid(world))
    assert "line1.serials" in e.value.errors
    with pytest.raises(RuleError) as e:
        svc.save_draft(None, header(supplier, grn_date=(date.today() + timedelta(days=1)).isoformat()),
                       [line(world)], user_id=uid(world))
    assert "grn_date" in e.value.errors
    with pytest.raises(RuleError) as e:
        svc.save_draft(None, header(supplier), [line(world, category_id="")], user_id=uid(world))
    assert "line1.category_id" in e.value.errors
    with pytest.raises(RuleError) as e:
        svc.save_draft(None, header(supplier), [{"description": ""}], user_id=uid(world))
    assert "lines" in e.value.errors


# ----------------------------------------------------------------------------- posting

def test_post_creates_cwip_assets(db, world, supplier):
    g = svc.save_draft(None, header(supplier, freight="90", location_id=world["store"].id),
                       [line(world, quantity="3", unit_price="1000", tax_percent="0", serials="S1\nS2\nS3")],
                       user_id=uid(world))
    created = svc.post(g, user_id=uid(world))
    db.session.commit()
    assert g.status == "posted" and len(created) == 3
    assert {a.serial_no for a in created} == {"S1", "S2", "S3"}
    assert all(a.status == AssetStatus.PENDING_COMMISSIONING.value for a in created)
    assert sum(a.cost for a in created) == D("3090.00")
    assert all(a.grn_line_id == g.lines[0].id and a.supplier_id == supplier.id for a in created)
    assert created[0].events.first().event_type == "received"
    assert svc.cwip_value() == D("3090.00")
    # CWIP is not depreciated
    assert dep.capitalised_on(created[0]) is None and dep.current_book_value(created[0]) is None
    with pytest.raises(RuleError):
        svc.post(g, user_id=uid(world))
    with pytest.raises(RuleError):
        svc.save_draft(g, header(supplier), [line(world)], user_id=uid(world))


def test_post_blocked_when_invoice_total_disagrees(db, world, supplier):
    g = svc.save_draft(None, header(supplier, invoice_total="1500"), [line(world)], user_id=uid(world))
    with pytest.raises(RuleError, match="invoice says"):
        svc.post(g, user_id=uid(world))
    g.invoice_total = D("1120.50")  # within ₹1 rounding tolerance of 1120.00
    assert len(svc.post(g, user_id=uid(world))) == 1


def test_post_enforces_category_required_fields(db, world, supplier):
    # Medical equipment requires a serial number in the test world.
    g = svc.save_draft(None, header(supplier), [line(world, serials="")], user_id=uid(world))
    with pytest.raises(RuleError) as e:
        svc.post(g, user_id=uid(world))
    assert any("Serial" in m for m in e.value.errors.values())


# ----------------------------------------------------------------------------- commissioning

def _cwip_asset(db, world, supplier, **line_kw):
    g = svc.save_draft(None, header(supplier, location_id=world["store"].id),
                       [line(world, **line_kw)], user_id=uid(world))
    a = svc.post(g, user_id=uid(world))[0]
    db.session.commit()
    return a


ALL_PASS = {k: "pass" for k in com.CHECKS}


def test_commission_fail_keeps_cwip(db, world, supplier):
    a = _cwip_asset(db, world, supplier)
    rec = com.commission(a, results={**ALL_PASS, "electrical": "fail"}, baseline_readings="leakage 50uA",
                         commissioned_on=None, no_warranty_reason=None, remarks=None, location_id=None,
                         department_id=None, user_id=uid(world, Role.BIOMED))
    assert rec.outcome == "fail" and a.status == AssetStatus.PENDING_COMMISSIONING.value and a.capitalised_on is None


def test_commission_gates(db, world, supplier):
    a = _cwip_asset(db, world, supplier)
    kw = dict(baseline_readings="ok readings", commissioned_on=None, no_warranty_reason=None, remarks=None,
              location_id=None, department_id=None, user_id=uid(world, Role.BIOMED))
    with pytest.raises(RuleError) as e:
        com.commission(a, results={**ALL_PASS, "safety": "na"}, **kw)
    assert "check.safety" in e.value.errors
    with pytest.raises(RuleError) as e:
        com.commission(a, results={k: "pass" for k in list(com.CHECKS)[:-1]}, **kw)
    assert "check.training" in e.value.errors
    with pytest.raises(RuleError) as e:
        com.commission(a, results=ALL_PASS, **{**kw, "baseline_readings": ""})
    assert "baseline_readings" in e.value.errors
    with pytest.raises(RuleError) as e:  # no warranty document and no reason
        com.commission(a, results=ALL_PASS, **kw)
    assert "no_warranty_reason" in e.value.errors
    with pytest.raises(RuleError) as e:
        com.commission(a, results=ALL_PASS, **{**kw, "commissioned_on": date.today() + timedelta(days=1)})
    assert "commissioned_on" in e.value.errors


def test_commission_pass_capitalises_and_places(db, world, supplier):
    a = _cwip_asset(db, world, supplier, warranty_months="24")
    on = date.today()
    rec = com.commission(a, results=ALL_PASS, baseline_readings="SpO2 98, leakage 40uA", commissioned_on=on,
                         no_warranty_reason="Warranty card to follow from vendor", remarks=None,
                         location_id=world["ward"].id, department_id=None, user_id=uid(world, Role.BIOMED))
    db.session.commit()
    assert rec.outcome == "pass"
    assert a.status == AssetStatus.IN_USE.value and a.location_id == world["ward"].id
    assert a.department_id == world["icu"].id
    assert a.capitalised_on == on and a.installation_date == on
    assert a.warranty_start == on and a.warranty_end is not None and a.warranty_end > on
    assert dep.capitalised_on(a) == on and dep.current_book_value(a) is not None
    with pytest.raises(RuleError):
        com.commission(a, results=ALL_PASS, baseline_readings="x" * 5, commissioned_on=None,
                       no_warranty_reason="n/a", remarks=None, location_id=None, department_id=None,
                       user_id=uid(world, Role.BIOMED))


def test_cwip_assets_skip_pm(db, world, supplier):
    from app.models import MaintenancePlan
    from app.services import pm
    a = _cwip_asset(db, world, supplier)
    plan = MaintenancePlan(name="PM", asset_id=a.id, frequency_value=6, start_date=date.today(), checklist=["x"])
    db.session.add(plan)
    db.session.commit()
    assert pm.plan_assets(plan) == []


# ----------------------------------------------------------------------------- HTTP and permissions

def _form(supplier, world, **lines):
    data = {"supplier_id": supplier.id, "grn_date": date.today().isoformat(), "tax_mode": "exclusive",
            "location_id": world["store"].id, "freight": "100", "installation": "",
            "l-1-kind": "asset", "l-1-description": "Patient monitor", "l-1-category_id": world["med"].id,
            "l-1-quantity": "2", "l-1-unit_price": "50000", "l-1-tax_percent": "12", "l-1-serials": "PM-1\nPM-2",
            "l-1-warranty_months": "12", "l-2-description": ""}
    data.update(lines)
    return data


def test_http_grn_to_commissioning(as_role, world, supplier, db):
    c = as_role(Role.STORE)
    assert c.get("/grn/new").status_code == 200
    r = c.post("/grn/new", data=_form(supplier, world))
    assert r.status_code == 302, r.data
    g = db.session.query(Grn).one()
    assert c.get(f"/grn/{g.id}").status_code == 200
    r = c.post(f"/grn/{g.id}/post")
    assert r.status_code == 302
    db.session.refresh(g)
    assert g.status == "posted"
    assets = db.session.query(Asset).filter(Asset.grn_line_id.isnot(None)).all()
    assert len(assets) == 2
    assert c.get("/commissioning").status_code == 200
    # The store cannot commission; a biomedical engineer can.
    assert c.get(f"/assets/{assets[0].id}/commission").status_code == 403
    c = as_role(Role.BIOMED)
    assert b"Commission" in c.get("/commissioning").data
    data = {f"check_{k}": "pass" for k in com.CHECKS}
    data.update(baseline_readings="Leakage 30uA, NIBP ok", commissioned_on=date.today().isoformat(),
                location_id=world["ward"].id)
    data["warranty_file"] = (io.BytesIO(PDF), "warranty.pdf")
    r = c.post(f"/assets/{assets[0].id}/commission", data=data, content_type="multipart/form-data")
    assert r.status_code == 302, r.data
    db.session.refresh(assets[0])
    assert assets[0].status == AssetStatus.IN_USE.value
    assert db.session.query(Commissioning).count() == 1
    assert com.has_warranty_document(assets[0])


def test_http_form_errors_rerender(as_role, world, supplier, db):
    c = as_role(Role.STORE)
    r = c.post("/grn/new", data=_form(supplier, world, **{"l-1-serials": "ONLY-ONE"}))
    assert r.status_code == 200 and b"serial number(s) for quantity 2" in r.data
    assert db.session.query(Grn).count() == 0


@pytest.mark.parametrize("role,path,expected", [
    (Role.BIOMED, "/grn", 403), (Role.FINANCE, "/grn", 200), (Role.FINANCE, "/grn/new", 403),
    (Role.AUDITOR, "/commissioning", 200), (Role.STAFF, "/commissioning", 403), (Role.INCHARGE, "/grn", 403),
])
def test_permissions(as_role, world, supplier, role, path, expected):
    assert as_role(role).get(path).status_code == expected


def test_finance_cannot_post(as_role, world, supplier, db):
    g = svc.save_draft(None, header(supplier), [line(world)], user_id=uid(world))
    db.session.commit()
    assert as_role(Role.FINANCE).post(f"/grn/{g.id}/post").status_code == 403
