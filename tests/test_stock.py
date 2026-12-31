"""EAMS FRS slice 2: spare parts (FR-6.1 balances, FR-6.2 reservations / issues / returns,
FR-6.3 chargeback with markup and MRP cap)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.models import Asset, Part, Role, StockMove, StockPoint, Supplier, Ticket
from app.services import grn as grn_svc
from app.services import stock as svc
from app.services import tickets as ticket_svc
from app.services.assets import create as create_asset
from app.services.common import RuleError

D = Decimal


@pytest.fixture()
def stock(db, world):
    main = StockPoint(name="Biomed store", markup_percent=D("10"))
    ward = StockPoint(name="ICU trolley")
    sensor = Part(code="SPO2-SENSOR", name="SpO2 sensor", standard_cost=D("1000"), mrp=D("1050"))
    gel = Part(code="ECG-GEL", name="ECG gel", unit="tube", is_consumable=True, tracks_batch=True, tracks_expiry=True)
    db.session.add_all([main, ward, sensor, gel])
    asset, _ = create_asset({"name": "Monitor", "category_id": world["med"].id, "serial_no": "MON-1",
                             "department_id": world["icu"].id}, user_id=None,
                            fields=["name", "category_id", "serial_no", "department_id"])
    db.session.flush()
    t = ticket_svc.create(asset, problem="SpO2 reading drops", priority="high", user_id=world["users"][Role.STAFF].id)
    db.session.commit()
    return {"main": main, "ward": ward, "sensor": sensor, "gel": gel, "asset": asset, "ticket": t}


def test_receive_merges_lots_and_requires_tracking(db, stock):
    s, main, gel = stock["sensor"], stock["main"], stock["gel"]
    svc.receive(s, main, D(2))
    svc.receive(s, main, D(3))  # same cost (standard), same lot
    assert len(svc.lots(s.id, main.id)) == 1 and svc.on_hand(s.id, main.id) == D(5)
    svc.receive(s, main, D(1), unit_cost="900")
    assert len(svc.lots(s.id, main.id)) == 2
    with pytest.raises(RuleError, match="batch"):
        svc.receive(gel, main, D(5), expiry_date=date.today() + timedelta(days=90))
    with pytest.raises(RuleError, match="expiry"):
        svc.receive(gel, main, D(5), batch_no="B1")
    with pytest.raises(RuleError, match="expired"):
        svc.receive(gel, main, D(5), batch_no="B1", expiry_date=date.today() - timedelta(days=1))
    with pytest.raises(RuleError):
        svc.qty("0")
    with pytest.raises(RuleError):
        svc.qty("abc")


def test_issue_fefo_skips_expired_and_charges(db, stock):
    gel, main, t, a = stock["gel"], stock["main"], stock["ticket"], stock["asset"]
    soon, later = date.today() + timedelta(days=10), date.today() + timedelta(days=200)
    svc.receive(gel, main, D(5), unit_cost="50", batch_no="LATE", expiry_date=later)
    svc.receive(gel, main, D(2), unit_cost="40", batch_no="SOON", expiry_date=soon)
    expired = svc.receive(gel, main, D(4), unit_cost="30", batch_no="OLD", expiry_date=later).lot
    expired.expiry_date = date.today() - timedelta(days=1)  # it expired while on the shelf
    db.session.flush()
    assert svc.available(gel.id, main.id) == D(7)
    moves = svc.issue(gel, main, D(3), ticket=t)
    assert [m.lot.batch_no for m in moves] == ["SOON", "LATE"]
    assert [m.qty for m in moves] == [D(-2), D(-1)]
    assert svc.spares_cost(moves) == D("130.00")                     # 2x40 + 1x50
    # Charged to the asset's department with 10% markup (no MRP on the gel)
    assert all(m.charge_department_id == a.department_id for m in moves)
    assert sum(m.charge_amount for m in moves) == D("143.00")
    with pytest.raises(RuleError, match="only 4"):
        svc.issue(gel, main, D(5), ticket=t)


def test_mrp_caps_charge(db, stock):
    s, main, t = stock["sensor"], stock["main"], stock["ticket"]
    svc.receive(s, main, D(1))                      # cost 1000, +10% = 1100, MRP 1050
    m = svc.issue(s, main, D(1), ticket=t)[0]
    assert m.charge_amount == D("1050.00")


def test_return_unused_restores_lot_and_credits(db, stock):
    s, main, t = stock["sensor"], stock["main"], stock["ticket"]
    svc.receive(s, main, D(4), unit_cost="100")
    m = svc.issue(s, main, D(3), ticket=t)[0]
    r = svc.return_unused(m, D(2))
    assert svc.on_hand(s.id, main.id) == D(3)
    assert r.charge_amount == D("-220.00") and r.returns_move_id == m.id
    assert svc.spares_cost(svc.moves_for(ticket=t)) == D("100.00")
    with pytest.raises(RuleError, match="at most 1"):
        svc.return_unused(m, D(2))


def test_reservations_hold_stock_and_are_fulfilled(db, stock, world):
    s, main, t, a = stock["sensor"], stock["main"], stock["ticket"], stock["asset"]
    svc.receive(s, main, D(3))
    r = svc.reserve(s, main, D(2), ticket=t)
    assert svc.available(s.id, main.id) == D(1)
    other = Ticket(number="TKT-T-2", asset_id=a.id, problem="Another fault", priority="low", status="open")
    db.session.add(other)
    db.session.flush()
    with pytest.raises(RuleError, match="only 1"):
        svc.issue(s, main, D(2), ticket=other)         # cannot take the reserved units
    svc.issue(s, main, D(2), ticket=t)                  # own reservation does not block
    assert r.status == "fulfilled" and svc.available(s.id, main.id) == D(1)
    r2 = svc.reserve(s, main, D(1), ticket=t)
    assert svc.release_for(ticket=t) == 1 and r2.status == "cancelled"


def test_closed_jobs_refuse_spares(db, stock):
    s, main, t = stock["sensor"], stock["main"], stock["ticket"]
    svc.receive(s, main, D(1))
    t.status = "resolved"
    with pytest.raises(RuleError, match="resolved"):
        svc.issue(s, main, D(1), ticket=t)


def test_transfer_and_adjust(db, stock):
    gel, main, ward = stock["gel"], stock["main"], stock["ward"]
    exp = date.today() + timedelta(days=100)
    svc.receive(gel, main, D(10), unit_cost="50", batch_no="B7", expiry_date=exp)
    svc.transfer(gel, main, ward, D(4))
    assert svc.on_hand(gel.id, main.id) == D(6) and svc.on_hand(gel.id, ward.id) == D(4)
    moved = svc.lots(gel.id, ward.id)[0]
    assert (moved.batch_no, moved.expiry_date, moved.unit_cost) == ("B7", exp, D("50"))
    with pytest.raises(RuleError):
        svc.transfer(gel, main, main, D(1))
    m = svc.adjust(moved, D(3), reason="Count on 31-12")
    assert m.qty == D(-1) and svc.on_hand(gel.id, ward.id) == D(3)
    assert svc.adjust(moved, D(3), reason="recount") is None
    with pytest.raises(RuleError):
        svc.adjust(moved, D(2), reason="")


def test_balances_states_and_order_suggestion(db, stock):
    s, main = stock["sensor"], stock["main"]
    svc.set_level(s, main, bin="R2-B3", min_qty="1", reorder_qty="3", max_qty="10")
    svc.receive(s, main, D(2))
    b = svc.balances(part_id=s.id)[0]
    assert b.state == "low" and b.suggested_order == D(8) and b.level.bin == "R2-B3"
    with pytest.raises(RuleError):
        svc.set_level(s, main, bin=None, min_qty="5", reorder_qty="3", max_qty=None)


def test_grn_consumable_line_posts_to_stock(db, world, stock):
    sup = Supplier(name="Gel Co")
    db.session.add(sup)
    db.session.commit()
    exp = (date.today() + timedelta(days=365)).isoformat()
    g = grn_svc.save_draft(None, {"supplier_id": sup.id, "grn_date": date.today().isoformat(), "tax_mode": "exclusive",
                                  "freight": "20", "stock_point_id": stock["main"].id},
                           [{"kind": "consumable", "description": "ECG gel", "quantity": "10", "unit_price": "45",
                             "tax_percent": "0", "part_id": stock["gel"].id, "batch_no": "G-1", "expiry_date": exp}],
                           user_id=world["users"][Role.STORE].id)
    grn_svc.post(g, user_id=world["users"][Role.STORE].id)
    lot = svc.lots(stock["gel"].id, stock["main"].id)[0]
    assert lot.qty == D(10) and lot.unit_cost == D("47.0000") and lot.batch_no == "G-1"   # (450 + 20) / 10
    assert db.session.query(StockMove).filter_by(grn_line_id=g.lines[0].id).count() == 1


def test_grn_consumable_needs_part_and_point(db, world, stock):
    sup = Supplier(name="Gel Co")
    db.session.add(sup)
    db.session.commit()
    g = grn_svc.save_draft(None, {"supplier_id": sup.id, "grn_date": date.today().isoformat()},
                           [{"kind": "consumable", "description": "Gloves", "quantity": "1", "unit_price": "5"}],
                           user_id=world["users"][Role.STORE].id)
    with pytest.raises(RuleError) as e:
        grn_svc.post(g, user_id=world["users"][Role.STORE].id)
    assert "line1.part_id" in e.value.errors


# ----------------------------------------------------------------------------- HTTP

def test_http_issue_and_return_on_ticket(as_role, db, stock):
    s, main, t = stock["sensor"], stock["main"], stock["ticket"]
    svc.receive(s, main, D(2))
    db.session.commit()
    c = as_role(Role.BIOMED)
    page = c.get(f"/tickets/{t.id}")
    assert page.status_code == 200 and b"Spare parts" in page.data
    r = c.post(f"/stock/job/ticket/{t.id}/issue", data={"part_id": s.id, "stock_point_id": main.id, "qty": "1"})
    assert r.status_code == 302
    m = db.session.query(StockMove).filter_by(kind="issue").one()
    r = c.post(f"/stock/job/ticket/{t.id}/return", data={"move_id": m.id, "qty": "1"})
    assert r.status_code == 302 and svc.on_hand(s.id, main.id) == D(2)


def test_http_part_and_point_screens(as_role, db, stock):
    c = as_role(Role.STORE)
    for path in ("/stock/", "/stock/parts", f"/stock/parts/{stock['sensor'].id}", "/stock/points", "/stock/moves",
                 "/stock/parts/new"):
        assert c.get(path).status_code == 200, path
    r = c.post("/stock/parts/new", data={"code": "batt-9v", "name": "9V battery", "unit": "nos"})
    assert r.status_code == 302 and db.session.query(Part).filter_by(code="BATT-9V").one()
    r = c.post(f"/stock/parts/{stock['sensor'].id}/receive", data={"stock_point_id": stock["main"].id, "qty": "5"})
    assert r.status_code == 302 and svc.on_hand(stock["sensor"].id, stock["main"].id) == D(5)
    r = c.post("/stock/points", data={"name": "OT sub-store", "markup_percent": "5"})
    assert r.status_code == 302


@pytest.mark.parametrize("role,path,method,expected", [
    (Role.STAFF, "/stock/", "get", 403),
    (Role.FINANCE, "/stock/", "get", 200),
    (Role.FINANCE, "/stock/parts/new", "get", 403),
    (Role.BIOMED, "/stock/parts/new", "get", 403),
    (Role.AUDITOR, "/stock/moves", "get", 200),
])
def test_stock_permissions(as_role, stock, role, path, method, expected):
    assert getattr(as_role(role), method)(path).status_code == expected


def test_it_engineer_cannot_issue_to_medical_ticket(as_role, db, stock):
    svc.receive(stock["sensor"], stock["main"], D(1))
    db.session.commit()
    c = as_role(Role.IT)
    r = c.post(f"/stock/job/ticket/{stock['ticket'].id}/issue",
               data={"part_id": stock["sensor"].id, "stock_point_id": stock["main"].id, "qty": "1"})
    assert r.status_code == 403
