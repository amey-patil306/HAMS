"""EAMS FRS slice 7: telemetry ingest with persistent-threshold rules (FR-4.6, 4.7), API keys, and
Units-of-Production depreciation (FR-6.4)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.models import (ApiKey, AssetModel, Make, MeterReading, Role, TelemetryBreach, TelemetryReading, Ticket,
                        TicketStatus)
from app.models.mixins import utcnow
from app.services import depreciation as dep
from app.services import meters
from app.services import telemetry as tel
from app.services.assets import create as create_asset
from app.services.common import RuleError


@pytest.fixture()
def fridge(db, world):
    make = Make(name="Coldline")
    db.session.add(make)
    db.session.flush()
    model = AssetModel(name="VF-200", make_id=make.id, category_id=world["med"].id)
    db.session.add(model)
    db.session.flush()
    a = create_asset({"name": "Vaccine fridge", "category_id": world["med"].id, "serial_no": "VF-1",
                      "make_id": make.id, "model_id": model.id, "department_id": world["icu"].id,
                      "location_id": world["ward"].id},
                     user_id=None, fields=["name", "category_id", "serial_no", "make_id", "model_id", "department_id",
                                           "location_id"])[0]
    db.session.flush()
    return a, model


_clock = {"t": None}


def _send(a, values, metric="temperature"):
    """Readings one minute apart, always later than the previous call's (within the last hour)."""
    if _clock["t"] is None or _clock["t"] > utcnow():
        _clock["t"] = utcnow() - timedelta(minutes=50)
    items = []
    for v in values:
        _clock["t"] += timedelta(seconds=20)
        items.append({"asset": a.tag, "metric": metric, "value": v, "unit": "C", "at": _clock["t"].isoformat()})
    return tel.ingest(items, key=None)


@pytest.fixture(autouse=True)
def _reset_clock():
    _clock["t"] = None


# ----------------------------------------------------------------------------- rules and breaches

def test_persistent_breach_opens_and_clears(db, fridge):
    a, model = fridge
    rule = tel.save_rule(None, {"name": "Fridge warm", "metric": "temperature", "min_value": "2", "max_value": "8",
                                "persist_count": "3", "model_id": str(model.id), "action": "alert"})
    r = _send(a, [5, 9, 9])           # only two in a row outside
    assert r["accepted"] == 3 and r["breaches_opened"] == []
    r = _send(a, [9.5])               # third in a row
    assert len(r["breaches_opened"]) == 1
    b = tel.open_breach(rule, a)
    assert b is not None and b.last_value == D("9.5") and b.ticket_id is None
    _send(a, [10])
    assert b.last_value == D("10")
    _send(a, [6])                     # back inside: clears
    assert b.status == "cleared" and tel.open_breach(rule, a) is None


def test_spike_does_not_breach_and_low_limit(db, fridge):
    a, _ = fridge
    tel.save_rule(None, {"name": "Too cold", "metric": "temperature", "min_value": "2", "persist_count": "2",
                         "asset_id": str(a.id)})
    assert _send(a, [1, 5, 1, 5])["breaches_opened"] == []
    assert len(_send(a, [1.5, 1.2])["breaches_opened"]) == 1


def test_work_order_rule_drafts_one_ticket(db, fridge):
    a, model = fridge
    tel.save_rule(None, {"name": "Compressor vibration", "metric": "vibration", "max_value": "7",
                         "persist_count": "2", "model_id": str(model.id), "action": "work_order", "priority": "critical"})
    r = _send(a, [8, 9], metric="vibration")
    assert r["breaches_opened"][0]["ticket"]
    t = db.session.query(Ticket).one()
    assert t.source == "telemetry" and t.status == TicketStatus.OPEN.value and t.priority == "critical"
    _send(a, [3], metric="vibration")
    _send(a, [8, 9], metric="vibration")  # new breach reuses the still-open ticket
    assert db.session.query(Ticket).count() == 1
    assert db.session.query(TelemetryBreach).count() == 2


def test_rule_validation(db, fridge):
    a, model = fridge
    base = {"name": "R", "metric": "temperature", "max_value": "8", "model_id": str(model.id)}
    with pytest.raises(RuleError):
        tel.save_rule(None, {**base, "name": "Rule", "metric": "hours"})
    with pytest.raises(RuleError):
        tel.save_rule(None, {**base, "name": "Rule", "max_value": ""})
    with pytest.raises(RuleError):
        tel.save_rule(None, {**base, "name": "Rule", "min_value": "9"})
    with pytest.raises(RuleError):
        tel.save_rule(None, {**base, "name": "Rule", "asset_id": str(a.id)})
    with pytest.raises(RuleError):
        tel.save_rule(None, {**base, "name": "Rule", "metric": "Bad Metric!"})


# ----------------------------------------------------------------------------- ingest

def test_ingest_reports_bad_items_and_feeds_meters(db, fridge):
    a, _ = fridge
    r = tel.ingest([
        {"asset": a.tag, "metric": "hours", "value": 100},
        {"asset": a.tag, "metric": "hours", "value": 90},            # lower than last: rejected
        {"asset": "NOPE", "metric": "temperature", "value": 4},
        {"asset": a.tag, "metric": "temperature", "value": "x"},
        {"asset": a.tag, "metric": "temperature", "value": 4, "at": "2026-01-01T00:00:00"},  # no offset
        {"asset": a.tag, "metric": "temperature", "value": 4.5},
    ], key=None)
    assert r["accepted"] == 2 and r["rejected"] == 4
    assert [e["index"] for e in r["errors"]] == [1, 2, 3, 4]
    assert meters.current(a, "hours") == D("100")
    assert db.session.query(MeterReading).one().source == "api"
    assert db.session.query(TelemetryReading).count() == 1
    with pytest.raises(RuleError):
        tel.ingest([], key=None)
    with pytest.raises(RuleError):
        tel.ingest([{}] * (tel.MAX_BATCH + 1), key=None)


def test_api_keys(db, world):
    k, plain = tel.issue_key("BMS gateway", user_id=None)
    assert plain.startswith("hams_") and k.key_hash != plain and plain not in (k.prefix * 3)
    assert tel.authenticate(f"Bearer {plain}") is k and k.last_used_at is not None
    assert tel.authenticate("Bearer hams_wrong") is None
    assert tel.authenticate(plain) is None
    tel.revoke_key(k)
    assert tel.authenticate(f"Bearer {plain}") is None


def test_http_api(client, db, fridge):
    a, model = fridge
    k, plain = tel.issue_key("Gateway A", user_id=None)
    tel.save_rule(None, {"name": "Fridge warm", "metric": "temperature", "max_value": "8", "persist_count": "1",
                         "model_id": str(model.id)})
    db.session.commit()
    body = {"readings": [{"asset": a.tag, "metric": "temperature", "value": 9}]}
    assert client.post("/api/v1/telemetry", json=body).status_code == 401
    assert client.post("/api/v1/telemetry", json=body, headers={"Authorization": "Bearer hams_nope"}).status_code == 401
    r = client.post("/api/v1/telemetry", json=body, headers={"Authorization": f"Bearer {plain}"})
    assert r.status_code == 200 and r.get_json()["accepted"] == 1 and len(r.get_json()["breaches_opened"]) == 1
    assert "Set-Cookie" not in r.headers
    r = client.post("/api/v1/telemetry", json=[{"asset": "NOPE", "metric": "t", "value": 1}],
                    headers={"Authorization": f"Bearer {plain}"})
    assert r.status_code == 207 and r.get_json()["rejected"] == 1
    assert client.post("/api/v1/telemetry", data="junk", headers={"Authorization": f"Bearer {plain}"}).status_code == 400


def test_http_screens(as_role, db, fridge):
    a, model = fridge
    _send(a, [4, 5])
    db.session.commit()
    eng = as_role(Role.BIOMED)
    assert eng.get("/telemetry/").status_code == 200
    r = eng.post("/telemetry/rules/new", data={"name": "Warm", "metric": "temperature", "max_value": "8",
                                               "persist_count": "2", "asset_tag": a.tag, "action": "alert",
                                               "priority": "high", "active": "1"})
    assert r.status_code == 302
    assert eng.get(f"/telemetry/assets/{a.id}").status_code == 200
    assert b"Telemetry" in eng.get(f"/assets/{a.id}").data
    assert eng.post("/telemetry/keys", data={"name": "Gateway"}).status_code == 403   # admin only
    admin = as_role(Role.ADMIN)
    r = admin.post("/telemetry/keys", data={"name": "BMS gateway"})
    assert r.status_code == 200 and b"hams_" in r.data
    k = db.session.query(ApiKey).one()
    assert admin.post(f"/telemetry/keys/{k.id}/revoke").status_code == 302
    assert as_role(Role.STAFF).post("/telemetry/rules/new", data={}).status_code == 403


# ----------------------------------------------------------------------------- units of production

def test_uop_depreciation(db, world):
    med = world["med"]
    med.depreciation_method, med.residual_percent, med.uop_meter, med.uop_total_units = "UOP", 10, "hours", D("10000")
    a = create_asset({"name": "Dialysis machine", "category_id": med.id, "serial_no": "DM-1", "cost": "100000",
                      "purchase_date": (date.today() - timedelta(days=400)).isoformat(),
                      "department_id": world["icu"].id, "location_id": world["ward"].id},
                     user_id=None, fields=["name", "category_id", "serial_no", "cost", "purchase_date", "department_id",
                                           "location_id"])[0]
    db.session.flush()
    # No meter reading yet: falls back to straight line, so value is below cost.
    slm = dep.current_book_value(a)
    assert slm < D("100000")
    now = utcnow()
    meters.record(a, "hours", 0, user_id=None, at=now - timedelta(days=300))
    meters.record(a, "hours", 2000, user_id=None, at=now - timedelta(days=100))
    meters.record(a, "hours", 300, user_id=None, at=now - timedelta(days=50), reset=True, note="meter replaced")
    meters.record(a, "hours", 800, user_id=None, at=now - timedelta(days=1))
    assert meters.used_to(a, "hours") == D("2800")
    # 2800 of 10000 units: 100000 - 90000 * 0.28
    assert dep.current_book_value(a) == D("74800.00")
    # At day -60 only 2000 units had been used.
    assert dep.value_at(a, date.today() - timedelta(days=60)) == D("82000.00")
    meters.record(a, "hours", 20000, user_id=None)
    assert dep.current_book_value(a) == D("10000.00")  # floor at residual


def test_uop_category_master_validation(as_role, db, world):
    admin = as_role(Role.ADMIN)
    r = admin.post(f"/masters/category/{world['med'].id}/edit",
                   data={"name": world["med"].name, "asset_class": world["med"].asset_class, "depreciation_method": "UOP"})
    assert r.status_code == 200 and b"units expected" in r.data


def test_num_filter_has_no_scientific_notation():
    from app.utils import fmt_num
    assert fmt_num(D("23890.00")) == "23890"
    assert fmt_num(D("40.000")) == "40"
    assert fmt_num(D("2.8000")) == "2.8"
    assert fmt_num(D("0.25")) == "0.25"
    assert fmt_num(None) == ""
