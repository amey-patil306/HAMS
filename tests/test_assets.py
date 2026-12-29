"""FR-05 asset record and FR-06 status model."""
import pytest
from sqlalchemy import select

from app.models import AssetEvent, AssetStatus, AuditEntry, Make, Role
from app.services import assets as svc


def test_auto_tag_continues_after_imported_numbers(world, db):
    svc.create({"tag": "CHRC/IT/DESKTOP/0041", "name": "Desktop", "category_id": world["it"].id,
                "sub_category_id": world["desktop"].id}, user_id=None)
    a, _ = svc.create({"name": "Desktop", "category_id": world["it"].id, "sub_category_id": world["desktop"].id},
                      user_id=None)
    assert a.tag == "CHRC/IT/DESKTOP/0042"
    b, _ = svc.create({"name": "Keyboard", "category_id": world["it"].id}, user_id=None)
    assert b.tag == "CHRC/IT/0001"


def test_tag_unique_ignoring_case(world, db):
    svc.create({"tag": "ABC-1", "name": "X", "category_id": world["it"].id}, user_id=None)
    db.session.commit()
    with pytest.raises(svc.AssetError) as e:
        svc.create({"tag": "abc-1", "name": "Y", "category_id": world["it"].id}, user_id=None)
    assert "tag" in e.value.errors


def test_repeated_serial_for_same_make_model_warns(world, db):
    mk = Make(name="Dell")
    db.session.add(mk)
    db.session.flush()
    svc.create({"name": "PC", "category_id": world["it"].id, "make_id": mk.id, "serial_no": "NYNA040936"}, user_id=None)
    _, warnings = svc.create({"name": "PC", "category_id": world["it"].id, "make_id": mk.id,
                              "serial_no": "nyna040936"}, user_id=None)
    assert warnings and "NYNA040936".lower() in warnings[0].lower()
    with pytest.raises(svc.AssetError) as e:
        svc.create({"name": "PC", "category_id": world["it"].id, "make_id": mk.id, "serial_no": "NYNA040936"},
                   user_id=None, confirm_warnings=False)
    assert "__warning__" in e.value.errors


def test_required_fields_by_category(world):
    with pytest.raises(svc.AssetError) as e:
        svc.create({"name": "Ventilator", "category_id": world["med"].id}, user_id=None)
    assert "serial_no" in e.value.errors


def test_recovery_keys_are_refused(world):
    with pytest.raises(svc.AssetError):
        svc.create({"name": "Laptop", "category_id": world["it"].id,
                    "remarks": "123456-123456-123456-123456-123456-123456-123456-123456"}, user_id=None)


def test_money_is_exact_decimal(world, db):
    a, _ = svc.create({"name": "Bed", "category_id": world["it"].id, "cost": "1,23,456.785"}, user_id=None)
    db.session.commit()
    db.session.refresh(a)
    assert str(a.cost) == "123456.79"


def test_status_follows_location_store_flag(world, db):
    """G9 / FR-06 AC: returning an asset to IT stock shows it as In store."""
    a, _ = svc.create({"name": "Desktop", "category_id": world["it"].id, "location_id": world["it_store"].id}, user_id=None)
    assert a.status == AssetStatus.IN_STORE.value
    assert a.department_id == world["it_dept"].id  # department taken from the location
    svc.move(a, department_id=world["icu"].id, location_id=world["ward"].id)
    assert a.status == AssetStatus.IN_USE.value
    svc.move(a, department_id=world["it_dept"].id, location_id=world["it_store"].id)
    assert a.status == AssetStatus.IN_STORE.value
    assert a.events.count() == 3


def test_disposed_and_missing_assets_cannot_move(world, db):
    a, _ = svc.create({"name": "Desktop", "category_id": world["it"].id}, user_id=None)
    svc.change_status(a, "mark_missing", note="not found in audit")
    with pytest.raises(svc.AssetError):
        svc.move(a, department_id=world["icu"].id, location_id=None)
    svc.change_status(a, "mark_found", note="found in store room")
    a.status = AssetStatus.DISPOSED.value
    with pytest.raises(svc.AssetError):
        svc.move(a, department_id=world["icu"].id, location_id=None)
    with pytest.raises(svc.AssetError):
        svc.update(a, {"name": "x"}, allowed={"name"})


def test_status_transitions_need_reason_and_valid_state(world):
    a, _ = svc.create({"name": "Pump", "category_id": world["med"].id, "serial_no": "1", "location_id": world["ward"].id},
                      user_id=None)
    with pytest.raises(svc.AssetError):
        svc.change_status(a, "out_of_service", note="")
    with pytest.raises(svc.AssetError):
        svc.change_status(a, "return_to_service", note="ok now")  # not out of service
    svc.change_status(a, "out_of_service", note="sparks from cable")
    assert a.status == AssetStatus.OUT_OF_SERVICE.value
    svc.change_status(a, "return_to_service", note="cable replaced, tested")
    assert a.status == AssetStatus.IN_USE.value


def test_out_of_service_shows_red_warning_on_scan(as_role, world, db):
    a, _ = svc.create({"name": "Defibrillator", "category_id": world["med"].id, "serial_no": "D1",
                       "location_id": world["ward"].id}, user_id=None)
    svc.change_status(a, "out_of_service", note="failed safety test")
    db.session.commit()
    c = as_role(Role.STAFF)
    r = c.get(f"/scan?q={a.tag.lower()}", follow_redirects=True)
    assert b"DO NOT USE" in r.data and b"failed safety test" in r.data


def test_wrong_move_corrected_by_new_entry(world, db):
    a, _ = svc.create({"name": "Desktop", "category_id": world["it"].id, "location_id": world["it_store"].id}, user_id=None)
    db.session.flush()
    ev = svc.move(a, department_id=world["icu"].id, location_id=world["ward"].id)
    db.session.flush()
    fix = svc.correct_move(ev, note="wrong asset scanned")
    assert a.location_id == world["it_store"].id and a.status == AssetStatus.IN_STORE.value
    assert fix.corrects_event_id == ev.id and ev.corrected_by_event_id == fix.id
    assert db.session.execute(select(AssetEvent).where(AssetEvent.asset_id == a.id)).scalars().all().__len__() == 3
    with pytest.raises(svc.AssetError):
        svc.correct_move(ev, note="again")


def test_edit_records_old_and_new_values_with_device(as_role, world, db):
    a, _ = svc.create({"name": "Desktop", "category_id": world["it"].id, "serial_no": "S1"}, user_id=None)
    db.session.commit()
    c = as_role(Role.STORE)
    r = c.post(f"/assets/{a.id}/edit", data={"version": a.version, "name": "Desktop", "category_id": world["it"].id,
                                             "serial_no": "S2", "tag": a.tag},
               environ_base={"REMOTE_ADDR": "10.0.5.23"})
    assert r.status_code == 302
    e = db.session.execute(select(AuditEntry).where(AuditEntry.action == "update", AuditEntry.entity_type == "asset")).scalar_one()
    assert e.changes == {"serial_no": ["S1", "S2"]}
    assert e.username == "store_manager" and e.ip == "10.0.5.23"


def test_concurrent_edit_is_refused(as_role, world, db):
    a, _ = svc.create({"name": "Desktop", "category_id": world["it"].id}, user_id=None)
    db.session.commit()
    c = as_role(Role.STORE)
    r = c.post(f"/assets/{a.id}/edit", data={"version": a.version - 1 if a.version > 1 else 99, "name": "New"},
               follow_redirects=True)
    assert b"Someone else changed" in r.data


def test_search_pagination_and_filters(as_role, world, db):
    for i in range(60):
        svc.create({"name": f"Monitor {i}", "category_id": world["it"].id, "serial_no": f"MON{i:03d}"}, user_id=None)
    db.session.commit()
    c = as_role(Role.STORE)
    r = c.get("/assets/?q=mon05")
    assert b"Showing 1\xe2\x80\x9310 of 10" in r.data
    r = c.get("/assets/")
    assert b"Showing 1\xe2\x80\x9350 of 60" in r.data
    r = c.get("/assets/search.json?q=MON005")
    assert len(r.json) == 1 and r.json[0]["name"] == "Monitor 5"
    r = c.get("/assets/?q=100%25")  # wildcard characters are literal
    assert b"No assets match" in r.data


def test_create_via_form_and_label(as_role, world, db, app):
    c = as_role(Role.STORE)
    r = c.post("/assets/new", data={"name": "Wheelchair", "category_id": world["it"].id, "print_label": "1"})
    assert r.status_code == 302 and "/assets/labels" in r.headers["Location"]
    r = c.get(r.headers["Location"])
    assert r.status_code == 200 and b"CHOITHRAM HOSPITAL" in r.data
    assert db.session.execute(select(AuditEntry).where(AuditEntry.action == "label.print")).scalar_one()
