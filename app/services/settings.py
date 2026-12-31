"""Portal settings stored in the database, editable by the System Admin."""
from __future__ import annotations

from dataclasses import dataclass

from ..extensions import db
from ..models import Setting


@dataclass(frozen=True)
class SettingDef:
    key: str
    label: str
    default: str
    help: str = ""
    multiline: bool = False


DEFINITIONS = [
    SettingDef("hospital_name", "Hospital name (labels and reports)", "Choithram Hospital & Research Centre"),
    SettingDef("label_short_name", "Name printed on labels", "CHOITHRAM HOSPITAL"),
    SettingDef("portal_base_url", "Portal address for QR codes", "",
               "A stable LAN name, not an IP address, e.g. https://assets.chrc.local (FR-16). "
               "Reprint labels after changing it."),
    SettingDef("data_contact", "Data protection contact", "Data Protection Officer, IT Department",
               "Name, phone and email shown on the privacy notice (FR-25)."),
    SettingDef("retention_policy", "Retention periods", (
        "Asset register and history: life of the asset + 8 years after disposal\n"
        "Audit log: 8 years, access restricted to Auditor and Admin\n"
        "User accounts: disabled accounts kept for history; personal details erased on valid request\n"
        "Import files and error files: 1 year\n"
        "Backups: 30 days rolling"), "To be approved by the legal team.", multiline=True),
    SettingDef("not_seen_days", "Flag assets not seen for (days)", "180"),
    SettingDef("escalation_days", "Escalate overdue critical items to the department head after (days)", "7",
               "FR-19: applies to overdue PM / calibration and open tickets on High-criticality equipment."),
    SettingDef("sla_matrix", "SLA by criticality: response and resolution (minutes)",
               "High: 30, 480\nMedium: 120, 1440\nLow: 480, 4320",
               "EAMS FR-4.4. One line per tier: <tier>: <response minutes>, <resolution minutes>. A Critical-priority "
               "fault always uses the High tier. Time spent waiting for parts / vendor does not count.", multiline=True),
    SettingDef("qa_verification", "QA verification before closing a work order", "high",
               "all = every breakdown; high = High-criticality assets and Critical faults; none = never."),
    SettingDef("skill_catalogue", "Engineer skills / certifications", (
        "High voltage\nImaging / radiation\nLife support\nMedical gases\nLasers\nNetworking"),
               "One per line. Set required skills on a category and held skills on each engineer.", multiline=True),
    SettingDef("calibration_grace_days", "Days a safety-critical asset may run past its calibration due date", "0",
               "After this, the asset is put on QA hold automatically and cannot be returned to service."),
    SettingDef("labour_rate_per_hour", "Internal engineer labour rate (₹ per hour) for cost of ownership", "450"),
    SettingDef("finance_approval_limit", "Disposals above this book value (₹) need Finance approval", "50000"),
]
_BY_KEY = {d.key: d for d in DEFINITIONS}


def get(key: str) -> str:
    row = db.session.get(Setting, key)
    if row is not None and row.value is not None:
        return row.value
    return _BY_KEY[key].default if key in _BY_KEY else ""


def set_many(values: dict[str, str]) -> None:
    for key, value in values.items():
        if key not in _BY_KEY:
            continue
        value = (value or "").strip()
        row = db.session.get(Setting, key)
        if row is None:
            db.session.add(Setting(key=key, value=value))
        elif row.value != value:
            row.value = value


def all_values() -> dict[str, str]:
    return {d.key: get(d.key) for d in DEFINITIONS}


def skill_catalogue() -> list[str]:
    return [" ".join(x.split()) for x in (get("skill_catalogue") or "").splitlines() if x.strip()]
