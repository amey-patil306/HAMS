"""`flask --app wsgi demo-data`: fills a DEVELOPMENT database with a small, realistic set of
medical equipment, users for every role, PM / calibration history, tickets, a contract, a recall,
a transfer, a disposal request and a verification, so every screen has something to show.

Refuses to run unless HAMS_ENV=development. Makes and models are fictional.
Demo accounts share DEMO_PASSWORD below (development only; never use on a real install)."""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import click
from flask import current_app
from sqlalchemy import func, select

from .extensions import db
from .models import (Asset, AssetModel, Category, Contract, ContractVisit, Department, Location, Make,
                     MaintenancePlan, Role, Supplier, User, WorkOrder)
from .models.mixins import utcnow
from .services import assets as asset_svc
from .services import audit
from .services import control as ctl
from .services import incidents as inc_svc
from .services import pm as pm_svc
from .services import tickets as tk
from .utils import today_local

DEMO_PASSWORD = "Demo-ward-2026"

USERS = [  # username, full name, role, departments
    ("store.manager", "Ravi Store", Role.STORE, []),
    ("biomed.eng", "Priya Biomedical", Role.BIOMED, []),
    ("it.support", "Arjun IT", Role.IT, []),
    ("finance.officer", "Meera Finance", Role.FINANCE, []),
    ("quality.auditor", "Sanjay Auditor", Role.AUDITOR, []),
    ("icu.incharge", "Dr. Kavita ICU", Role.INCHARGE, ["ICU"]),
    ("er.incharge", "Dr. Rohan Emergency", Role.INCHARGE, ["Emergency"]),
    ("icu.nurse", "Sister Anita", Role.STAFF, ["ICU"]),
    ("maint.planner", "Vikram Planner", Role.PLANNER, []),
    ("qa.engineer", "Neha QA", Role.QA, []),
]

DEPTS = [("ICU", "ICU"), ("Emergency", "ER"), ("Operation Theatre", "OT"), ("Radiology", "RAD")]
LOCS = [("Main Block", "2", "ICU", "Bed 1-10", "ICU"), ("Main Block", "2", "ICU", "Bed 11-20", "ICU"),
        ("Main Block", "G", "Emergency", "Triage", "Emergency"), ("Main Block", "1", "OT", "OT-1", "Operation Theatre"),
        ("Main Block", "1", "OT", "OT-2", "Operation Theatre"), ("Main Block", "B", "Radiology", "CT room", "Radiology")]

# make, model, sub-name, count, dept, criticality, cost, years old, serial prefix
EQUIPMENT = [
    ("VitaSense", "VS-500 Patient Monitor", "Patient monitor", 6, "ICU", "High", "185000", 3, "VS5-"),
    ("BreathWell", "BW-Vent 9", "Ventilator", 3, "ICU", "High", "1250000", 2, "BWV9-"),
    ("InfuMed", "IP-200 Infusion Pump", "Infusion pump", 5, "ICU", "High", "78000", 4, "IP200-"),
    ("CardioLine", "CL-Defib 3", "Defibrillator", 2, "Emergency", "High", "320000", 5, "CLD3-"),
    ("VitaSense", "VS-500 Patient Monitor", "Patient monitor", 2, "Emergency", "High", "185000", 6, "VS5E-"),
    ("SurgiLux", "SL-Light 700", "OT light", 2, "Operation Theatre", "Medium", "410000", 7, "SLL7-"),
    ("ThermaCut", "TC-ESU 40", "Electrosurgical unit", 2, "Operation Theatre", "High", "560000", 3, "TCE4-"),
    ("RayCore", "RC-Xray Mobile", "Mobile X-ray", 1, "Radiology", "High", "2400000", 4, "RCXM-"),
]


def _get_or_create(model, defaults=None, **where):
    obj = db.session.execute(select(model).filter_by(**where)).scalar_one_or_none()
    if obj is None:
        obj = model(**where, **(defaults or {}))
        db.session.add(obj)
        db.session.flush()
    return obj


@click.command("demo-data")
def demo_data():
    """Fill a development database with demo records (refuses outside development)."""
    if current_app.config.get("ENV_NAME") != "development":
        raise click.ClickException("demo-data runs only with HAMS_ENV=development.")
    if db.session.execute(select(Make).where(Make.name == "VitaSense")).first():
        raise click.ClickException("Demo data is already loaded.")
    t = today_local()
    with audit.system_actor("demo-data"):
        users = {}
        for uname, full, role, depts in USERS:
            u = db.session.execute(select(User).where(func.lower(User.username) == uname)).scalar_one_or_none()
            if u is None:
                u = User(username=uname, full_name=full, role=role.value)
                u.set_password(DEMO_PASSWORD, temporary=False)
                db.session.add(u)
            users[uname] = u
        depts = {name: _get_or_create(Department, {"code": code}, name=name) for name, code in DEPTS}
        for uname, _, _, dnames in USERS:
            users[uname].departments = [depts[d] for d in dnames]
        locs = {}
        for b, fl, ward, room, dname in LOCS:
            locs.setdefault(dname, []).append(_get_or_create(Location, {"department_id": depts[dname].id},
                                                             building=b, floor=fl, ward=ward, room=room))
        med = db.session.execute(select(Category).where(Category.code == "MED", Category.parent_id.is_(None))).scalar_one()
        med.depreciation_method, med.residual_percent = "SLM", 5
        it = db.session.execute(select(Category).where(Category.code == "IT", Category.parent_id.is_(None))).scalar_one()
        it.depreciation_method, it.residual_percent = "WDV", 5
        sup = _get_or_create(Supplier, {"phone": "0731-0000000"}, name="Central India Medical Services")
        sup2 = _get_or_create(Supplier, name="Precision Calibration Lab")

        assets: dict[str, list[Asset]] = {}
        models: dict[str, AssetModel] = {}
        for make_name, model_name, sub_name, count, dname, crit, cost, age, sp in EQUIPMENT:
            mk = _get_or_create(Make, name=make_name)
            md = _get_or_create(AssetModel, {"category_id": med.id}, name=model_name, make_id=mk.id)
            models[model_name] = md
            for i in range(count):
                bought = t - timedelta(days=365 * age + 17 * i)
                a, _ = asset_svc.create({
                    "name": sub_name, "category_id": str(med.id), "make_id": str(mk.id),
                    "model_id": str(md.id), "serial_no": f"{sp}{1001 + i}", "department_id": str(depts[dname].id),
                    "location_id": str(locs[dname][i % len(locs[dname])].id), "criticality": crit,
                    "purchase_date": bought.isoformat(), "installation_date": bought.isoformat(), "cost": cost,
                    "warranty_end": (bought + timedelta(days=365 * 3 + 20)).isoformat(), "supplier_id": str(sup.id),
                }, user_id=None, note="Demo data")
                assets.setdefault(model_name, []).append(a)
                if i % 3 != 2:
                    a.last_seen_at, a.last_seen_location = utcnow() - timedelta(days=3 * i), locs[dname][0].name
        db.session.flush()

        # --- PM / calibration / safety plans, with history
        plans = [
            MaintenancePlan(name="Patient monitor quarterly PM", plan_type="pm", model_id=models["VS-500 Patient Monitor"].id,
                            frequency_value=3, frequency_unit="months", start_date=t - timedelta(days=100), team="biomedical",
                            checklist=["Visual inspection and cleaning", "NIBP accuracy check", "SpO2 simulator check",
                                       "ECG lead test", "Alarm test", "Battery backup test"]),
            MaintenancePlan(name="Ventilator monthly PM", plan_type="pm", model_id=models["BW-Vent 9"].id,
                            frequency_value=1, frequency_unit="months", start_date=t - timedelta(days=40), team="biomedical",
                            checklist=["Filter change", "Leak test", "O2 sensor calibration", "Alarm test"]),
            MaintenancePlan(name="Infusion pump annual calibration", plan_type="calibration",
                            model_id=models["IP-200 Infusion Pump"].id, frequency_value=12, frequency_unit="months",
                            start_date=t - timedelta(days=20), team="vendor", agency="Precision Calibration Lab",
                            checklist=["Flow rate accuracy (±5%)", "Occlusion pressure", "Air-in-line detection"]),
            MaintenancePlan(name="Defibrillator electrical safety", plan_type="safety", model_id=models["CL-Defib 3"].id,
                            frequency_value=6, frequency_unit="months", start_date=t + timedelta(days=12), team="biomedical",
                            checklist=["Earth resistance", "Leakage current", "Energy delivery at 200 J"]),
        ]
        db.session.add_all(plans)
        db.session.flush()
        pm_svc.generate()
        biomed = users["biomed.eng"]
        # Monitors: first PM done ~95 days ago (on time), second cycle now due soon / overdue
        for wo in db.session.execute(select(WorkOrder).where(WorkOrder.plan_id == plans[0].id)).scalars().all()[:5]:
            pm_svc.complete(wo, results={c: "pass" for c in plans[0].checklist}, certificate_no=None,
                            engineer_name=biomed.full_name, completed_on=t - timedelta(days=95), notes="Routine PM",
                            user_id=biomed.id)
        # Pumps: two calibrated (pass), one FAILED -> out of service + ticket
        pump_wos = db.session.execute(select(WorkOrder).where(WorkOrder.plan_id == plans[2].id)).scalars().all()
        for n, wo in enumerate(pump_wos[:3]):
            res = {c: "pass" for c in plans[2].checklist}
            if n == 2:
                res["Flow rate accuracy (±5%)"] = "fail"
            pm_svc.complete(wo, results=res, certificate_no=f"PCL/2026/{4410 + n}", engineer_name="Precision Calibration Lab",
                            completed_on=t - timedelta(days=2), notes=None, user_id=biomed.id,
                            reference_standard="Infusion device analyser IDA-5 (lab standard)",
                            reference_cert_no="NABL/CC-2291/2026", reference_cert_expiry=t + timedelta(days=200))

        # --- Tickets in different states
        mon = assets["VS-500 Patient Monitor"]
        nurse, icu_head = users["icu.nurse"], users["icu.incharge"]
        t1 = tk.create(mon[1], problem="SpO2 reading drops to zero intermittently", priority="high", user_id=nurse.id, source="scan")
        t1.opened_at = utcnow() - timedelta(days=3, hours=4)
        tk.approve(t1, user=icu_head)
        tk.assign(t1, engineer_id=biomed.id, vendor=None)
        t1.assigned_at = t1.opened_at + timedelta(minutes=35)
        tk.start(t1)
        t2 = tk.create(assets["BW-Vent 9"][0], problem="High pressure alarm during self test", priority="critical",
                       user_id=icu_head.id)
        t2.opened_at = utcnow() - timedelta(hours=5)
        t3 = tk.create(mon[3], problem="Display flickering", priority="medium", user_id=nurse.id)
        t3.opened_at = utcnow() - timedelta(days=6)
        tk.approve(t3, user=icu_head)
        tk.assign(t3, engineer_id=biomed.id, vendor=None)
        t3.assigned_at = t3.opened_at + timedelta(hours=2)
        tk.start(t3)
        t3.started_at = t3.assigned_at
        tk.resolve(t3, work_done="Replaced display ribbon cable", parts="LCD ribbon cable", cost="2400",
                   user_id=biomed.id)
        t3.resolved_at = t3.opened_at + timedelta(hours=26)
        if tk.qa_required(t3):
            tk.qa_verify(t3, user=users["qa.engineer"], passed=True)
        tk.confirm(t3, user=nurse, satisfied=True)
        tk.close(t3, user=icu_head)
        t4 = tk.create(assets["CL-Defib 3"][1], problem="Battery not holding charge", priority="high",
                       user_id=users["er.incharge"].id)
        t4.opened_at = utcnow() - timedelta(days=1, hours=2)
        tk.assign(t4, engineer_id=None, vendor="CardioLine service centre")
        t4.assigned_at = t4.opened_at + timedelta(hours=1)
        tk.start(t4)
        tk.resolve(t4, work_done="Battery pack replaced by vendor", parts="Li-ion battery pack", cost="18500",
                   user_id=biomed.id)
        t4.resolved_at = utcnow() - timedelta(hours=3)

        # --- AMC contract ending in 45 days, with missed visits
        c = Contract(number="AMC/VS/2026-01", contract_type="AMC", supplier_id=sup.id, start_date=t - timedelta(days=320),
                     end_date=t + timedelta(days=45), value=Decimal("145000"), visits_per_year=4, response_hours=24,
                     notes="Covers labour and spares except batteries.", assets=mon[:6])
        db.session.add(c)
        db.session.flush()
        db.session.add(ContractVisit(contract_id=c.id, visit_date=t - timedelta(days=240), engineer="Service engineer",
                                     notes="Quarterly PM visit", recorded_by_id=biomed.id))
        db.session.add(Contract(number="CMC/BW/2025-07", contract_type="CMC", supplier_id=sup.id,
                                start_date=t - timedelta(days=150), end_date=t + timedelta(days=215),
                                value=Decimal("380000"), visits_per_year=2, response_hours=6, assets=assets["BW-Vent 9"]))

        # --- Manufacturer recall on pumps, serials IP200-1001..IP200-1003
        rc = inc_svc.create(kind="recall", title="IP-200 free-flow risk when door latch is worn",
                            description="Manufacturer field safety notice: inspect door latch; replace latch kit on affected units.",
                            severity="critical", occurred_on=t - timedelta(days=4), reference="FSCA-IM-2026-017",
                            user_id=users["store.manager"].id, make_id=models["IP-200 Infusion Pump"].make_id,
                            model_id=models["IP-200 Infusion Pump"].id, serial_from="IP200-1001", serial_to="IP200-1003")
        inc_svc.add_units(rc, inc_svc.select_units(model_id=rc.model_id, serial_from=rc.serial_from,
                                                   serial_to=rc.serial_to), out_of_service=True)
        db.session.flush()
        first = rc.units[0]
        inc_svc.record_action(first, action="repaired", note="Latch kit replaced, flow test passed", user_id=biomed.id)

        # --- Pending transfer, disposal request, verification
        ctl.request_transfer(mon[5], to_department_id=depts["Emergency"].id, to_location_id=locs["Emergency"][0].id,
                             reason="Extra monitor needed for triage surge", receiver_name="Staff nurse on duty",
                             is_loan=True, return_due=t + timedelta(days=14), user_id=users["store.manager"].id)
        old_light = assets["SL-Light 700"][1]
        ctl.request_disposal(old_light, reason="Beyond economical repair; spares discontinued",
                             assessment="Arm joint cracked, bulb assembly obsolete. Repair estimate exceeds 60% of replacement.",
                             user_id=biomed.id)
        v = ctl.start_verification(department_id=depts["ICU"].id, location_id=None, user_id=nurse.id)
        for a in mon[:4] + assets["BW-Vent 9"][:2]:
            ctl.record_scan(v, a.tag, user_id=nurse.id)
        ctl.record_scan(v, assets["CL-Defib 3"][0].tag, user_id=nurse.id)

        db.session.commit()
    n = db.session.execute(select(func.count()).select_from(Asset)).scalar_one()
    click.echo(f"Demo data loaded. {n} assets in total. Demo users: {', '.join(u[0] for u in USERS)} "
               f"(password is DEMO_PASSWORD in app/demo.py).")
