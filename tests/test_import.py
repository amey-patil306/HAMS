"""FR-23 import: preview, mapping, blank cells, refusal of secrets, error file, traceability."""
import io

from sqlalchemy import func, select

from app.models import Asset, AuditEntry, Department, ImportBatch, Role
from app.services import assets as svc
from app.services import masters

CSV = (
    "code,name,category,serial_no,department,purchase_date,warranty_end,details\n"
    "CHRC/IT/DESKTOP/0001,Desktop,IT,1N15100FQR,ICU,,2028-07-24,PC: WINGB-312-05\n"
    "CHRC/IT/MONITOR/0001,Monitor,IT,1N252402RT,PATHALOGY,,,PC: WINGB-312-05\n"
    "CHRC/IT/UPS/0001,UPS,IT,,ICU,01-13-2025,,\n"
    "CHRC/IT/UPS/0001,UPS again,IT,,ICU,,,\n"
)


def upload(c, text, name="assets.csv", **form):
    data = {"file": (io.BytesIO(text.encode("utf-8")), name), **form}
    return c.post("/imports/upload", data=data, content_type="multipart/form-data")


def latest_batch(db):
    return db.session.execute(select(ImportBatch).order_by(ImportBatch.id.desc())).scalars().first()


def test_preview_does_not_touch_register(as_role, db):
    c = as_role(Role.STORE)
    r = upload(c, CSV)
    assert r.status_code == 302
    b = latest_batch(db)
    assert b.counts == {"add": 1, "change": 0, "unchanged": 0, "reject": 3}
    assert db.session.execute(select(func.count()).select_from(Asset)).scalar_one() == 0
    page = c.get(f"/imports/{b.id}").data
    assert b"PATHALOGY" in page  # offered for mapping
    assert b"not a date" in page and b"Tag repeated" in page


def test_mapping_then_confirm_links_records_to_batch(as_role, world, db):
    c = as_role(Role.STORE)
    upload(c, CSV)
    b = latest_batch(db)
    pathology = Department(name="Pathology")
    db.session.add(pathology)
    db.session.commit()
    c.post(f"/imports/{b.id}/map", data={"map:department|PATHALOGY": str(pathology.id)})
    db.session.refresh(b)
    assert b.counts["add"] == 2
    r = c.post(f"/imports/{b.id}/confirm")
    assert r.status_code == 302
    assets = db.session.execute(select(Asset).order_by(Asset.tag)).scalars().all()
    assert [a.tag for a in assets] == ["CHRC/IT/DESKTOP/0001", "CHRC/IT/MONITOR/0001"]
    mon = assets[1]
    assert mon.department_id == pathology.id and mon.import_batch_id == b.id
    assert mon.computer_name == "WINGB-312-05" and mon.status == "in_use"
    created = db.session.execute(select(AuditEntry).where(AuditEntry.action == "create",
                                                          AuditEntry.entity_type == "asset")).scalars().all()
    assert len(created) == 2 and all(e.context["import_batch"] == b.id for e in created)
    # error file lists every rejected row with its reason
    err = c.get(f"/imports/{b.id}/errors.csv").data.decode("utf-8-sig")
    assert err.count("\n") == 3 and "not a date" in err and "Tag repeated" in err
    # the alias is remembered: a second file with the same spelling maps automatically
    upload(c, "code,name,category,department\nX-1,Scanner,IT,pathalogy\n")
    assert latest_batch(db).counts["add"] == 1


def test_blank_cells_do_not_erase_unless_chosen(as_role, world, db):
    a, _ = svc.create({"tag": "T-1", "name": "Printer", "category_id": world["it"].id, "serial_no": "SER1",
                       "remarks": "keep me"}, user_id=None)
    db.session.commit()
    c = as_role(Role.STORE)
    upload(c, "tag,name,serial_no,remarks\nT-1,Printer,,\n")
    assert latest_batch(db).counts["unchanged"] == 1
    upload(c, "tag,name,serial_no,remarks\nT-1,Printer,SER2,\n")
    b = latest_batch(db)
    assert b.counts["change"] == 1
    c.post(f"/imports/{b.id}/confirm")
    db.session.refresh(a)
    assert a.serial_no == "SER2" and a.remarks == "keep me"
    upload(c, "tag,name,serial_no,remarks\nT-1,Printer,SER2,\n", overwrite_blanks="1")
    b = latest_batch(db)
    c.post(f"/imports/{b.id}/confirm")
    db.session.refresh(a)
    assert a.remarks is None


def test_files_with_password_columns_are_refused(as_role, db):
    c = as_role(Role.STORE)
    r = upload(c, "tag,name,category,BitLocker Recovery Key\nL-1,Laptop,IT,111111-222222\n")
    assert r.status_code == 302
    assert latest_batch(db) is None
    r = upload(c, "tag,name,category,remarks\nL-1,Laptop,IT,111111-222222-333333-444444-555555-666666-777777-888888\n")
    assert latest_batch(db).counts["reject"] == 1


def test_xlsx_template_round_trip(as_role, world, db):
    c = as_role(Role.STORE)
    data = c.get("/imports/template.xlsx").data
    assert data[:2] == b"PK"
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data))
    ws = wb["Assets"]
    ws.delete_rows(2)
    ws.append(["", "Laptop", "IT", "", "", "", "SN-9", "", "", "", "", "01-04-2026", "55000"])
    buf = io.BytesIO()
    wb.save(buf)
    r = c.post("/imports/upload", data={"file": (io.BytesIO(buf.getvalue()), "t.xlsx")}, content_type="multipart/form-data")
    b = latest_batch(db)
    assert b.counts["add"] == 1, list(b.rows)[0].errors
    c.post(f"/imports/{b.id}/confirm")
    a = db.session.execute(select(Asset)).scalar_one()
    assert a.tag == "CHRC/IT/0001" and str(a.cost) == "55000.00"


def test_merge_departments_keeps_total_count(world, db):
    """FR-04 AC: merging two spellings leaves one, with the same total asset count."""
    dup = Department(name="I.C.U.")
    db.session.add(dup)
    db.session.flush()
    for dept in (world["icu"], world["icu"], dup):
        svc.create({"name": "Monitor", "category_id": world["it"].id, "department_id": dept.id}, user_id=None)
    db.session.commit()
    masters.merge("department", dup.id, world["icu"].id)
    db.session.commit()
    assert db.session.execute(select(func.count()).select_from(Asset).where(Asset.department_id == world["icu"].id)).scalar_one() == 3
    assert dup.active is False and dup.merged_into_id == world["icu"].id
