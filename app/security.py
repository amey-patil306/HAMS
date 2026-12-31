"""FR-03: role and department checks, done on the server for every page, action,
export and download. Templates use ``can()`` only to hide links; the decorators and
query scopes below are what actually enforce access."""
from __future__ import annotations

from enum import StrEnum
from functools import wraps
from urllib.parse import urljoin, urlparse

from flask import abort, request
from flask_login import current_user
from sqlalchemy import false, or_, select

from .models import Asset, AssetClass, Category, Role


class P(StrEnum):
    USERS_MANAGE = "users.manage"
    MASTERS_MANAGE = "masters.manage"
    SETTINGS_MANAGE = "settings.manage"
    PRIVACY_MANAGE = "privacy.manage"
    ASSET_VIEW = "asset.view"
    ASSET_CREATE = "asset.create"
    ASSET_EDIT = "asset.edit"            # all register fields
    ASSET_EDIT_TECH = "asset.edit_tech"  # technical fields only
    ASSET_EDIT_FINANCE = "asset.edit_finance"
    ASSET_MOVE = "asset.move"
    ASSET_STATUS = "asset.status"        # out of service / maintenance / missing
    ASSET_LOCATION = "asset.location"    # "I saw it here" updates from a scan
    ASSET_EXPORT = "asset.export"
    FINANCE_VIEW = "finance.view"
    PERSONAL_VIEW = "personal.view"      # custodian / assigned-user names
    IMPORT_RUN = "import.run"
    AUDIT_VIEW = "audit.view"
    LABELS_PRINT = "labels.print"
    REPORTS_VIEW = "reports.view"
    # Phase 2 / 3
    TICKET_CREATE = "ticket.create"        # report a fault (everyone)
    TICKET_MANAGE = "ticket.manage"        # assign, work, resolve
    SERVICE_VIEW = "service.view"          # see tickets, work orders, incidents for visible assets
    PM_MANAGE = "pm.manage"                # plans and work-order completion
    CONTRACT_VIEW = "contract.view"
    CONTRACT_MANAGE = "contract.manage"
    INCIDENT_MANAGE = "incident.manage"
    TRANSFER_REQUEST = "transfer.request"
    TRANSFER_DECIDE = "transfer.decide"    # accept / reject (receiving in-charge or store)
    VERIFY_RUN = "verify.run"
    VERIFY_SIGNOFF = "verify.signoff"
    DISPOSAL_REQUEST = "disposal.request"
    DISPOSAL_APPROVE = "disposal.approve"
    DISPOSAL_COMPLETE = "disposal.complete"
    ATTACH_UPLOAD = "attach.upload"
    DEPRECIATION_MANAGE = "depreciation.manage"
    ALERTS_VIEW = "alerts.view"
    # EAMS FRS slice 1
    GRN_VIEW = "grn.view"                  # see GRNs and the CWIP register
    GRN_MANAGE = "grn.manage"              # create, edit, post, cancel GRNs
    ASSET_COMMISSION = "asset.commission"  # record commissioning; a pass capitalises the asset
    # EAMS FRS slice 2
    STOCK_VIEW = "stock.view"              # balances, parts, ledger
    STOCK_MANAGE = "stock.manage"          # parts, stock points, receipts, transfers, counts, reorder levels
    STOCK_ISSUE = "stock.issue"            # reserve, issue and return spares against tickets / work orders
    # EAMS FRS slice 3
    TICKET_APPROVE = "ticket.approve"      # approve requests, supervisor sign-off and closure
    QA_VERIFY = "qa.verify"                # QA verification of completed work
    # EAMS FRS slice 4
    QA_HOLD = "qa.hold"                    # hold / release tags, out-of-tolerance investigations
    # EAMS FRS slice 5
    METER_LOG = "meter.log"                # log operating hours / cycles / km
    # EAMS FRS slice 6
    SWAP_MANAGE = "swap.manage"            # stand-in units for calibration / repair (FR-3.2)
    CLAIM_MANAGE = "claim.manage"          # warranty / AMC claims (FR-5.3)
    TELEMETRY_RULES = "telemetry.rules"    # threshold rules on IoT / SCADA readings (FR-4.6)
    API_KEYS = "api.keys"                  # issue and revoke machine API keys


_ALL = set(P)
_ENGINEER = {P.ASSET_VIEW, P.ASSET_EDIT_TECH, P.ASSET_STATUS, P.ASSET_LOCATION, P.ASSET_EXPORT,
             P.PERSONAL_VIEW, P.LABELS_PRINT, P.REPORTS_VIEW, P.TICKET_CREATE, P.TICKET_MANAGE, P.SERVICE_VIEW,
             P.PM_MANAGE, P.CONTRACT_VIEW, P.CONTRACT_MANAGE, P.INCIDENT_MANAGE, P.VERIFY_RUN, P.ATTACH_UPLOAD,
             P.ALERTS_VIEW, P.ASSET_COMMISSION, P.STOCK_VIEW, P.STOCK_ISSUE, P.METER_LOG, P.SWAP_MANAGE,
             P.CLAIM_MANAGE, P.TELEMETRY_RULES}
ROLE_PERMISSIONS: dict[Role, set[P]] = {
    # Admin runs the system. Nobody, Admin included, can edit or delete audit records.
    Role.ADMIN: _ALL,
    Role.STORE: {P.ASSET_VIEW, P.ASSET_CREATE, P.ASSET_EDIT, P.ASSET_EDIT_TECH, P.ASSET_EDIT_FINANCE,
                 P.ASSET_MOVE, P.ASSET_STATUS, P.ASSET_LOCATION, P.ASSET_EXPORT, P.FINANCE_VIEW,
                 P.PERSONAL_VIEW, P.IMPORT_RUN, P.LABELS_PRINT, P.REPORTS_VIEW, P.TICKET_CREATE, P.SERVICE_VIEW,
                 P.CONTRACT_VIEW, P.CONTRACT_MANAGE, P.TRANSFER_REQUEST, P.TRANSFER_DECIDE, P.VERIFY_RUN,
                 P.VERIFY_SIGNOFF, P.DISPOSAL_REQUEST, P.DISPOSAL_APPROVE, P.DISPOSAL_COMPLETE, P.ATTACH_UPLOAD,
                 P.ALERTS_VIEW, P.INCIDENT_MANAGE, P.GRN_VIEW, P.GRN_MANAGE, P.STOCK_VIEW, P.STOCK_MANAGE, P.STOCK_ISSUE,
                 P.SWAP_MANAGE, P.CLAIM_MANAGE},
    Role.BIOMED: set(_ENGINEER),
    Role.IT: set(_ENGINEER),
    Role.INCHARGE: {P.ASSET_VIEW, P.ASSET_LOCATION, P.ASSET_EXPORT, P.PERSONAL_VIEW, P.REPORTS_VIEW,
                    P.TICKET_CREATE, P.TICKET_APPROVE, P.SERVICE_VIEW, P.TRANSFER_REQUEST, P.TRANSFER_DECIDE, P.VERIFY_RUN,
                    P.VERIFY_SIGNOFF, P.ALERTS_VIEW},
    Role.STAFF: {P.ASSET_VIEW, P.ASSET_LOCATION, P.TICKET_CREATE, P.VERIFY_RUN, P.METER_LOG},
    Role.FINANCE: {P.ASSET_VIEW, P.ASSET_EDIT_FINANCE, P.ASSET_EXPORT, P.FINANCE_VIEW, P.REPORTS_VIEW,
                   P.CONTRACT_VIEW, P.DISPOSAL_APPROVE, P.DEPRECIATION_MANAGE, P.ALERTS_VIEW, P.GRN_VIEW, P.STOCK_VIEW},
    Role.PLANNER: {P.ASSET_VIEW, P.ASSET_STATUS, P.ASSET_LOCATION, P.ASSET_EXPORT, P.PERSONAL_VIEW, P.LABELS_PRINT,
                   P.REPORTS_VIEW, P.TICKET_CREATE, P.TICKET_MANAGE, P.TICKET_APPROVE, P.SERVICE_VIEW, P.PM_MANAGE,
                   P.CONTRACT_VIEW, P.INCIDENT_MANAGE, P.ATTACH_UPLOAD, P.ALERTS_VIEW, P.STOCK_VIEW, P.STOCK_ISSUE,
                   P.VERIFY_RUN, P.METER_LOG, P.SWAP_MANAGE, P.CLAIM_MANAGE, P.TELEMETRY_RULES},
    Role.QA: {P.ASSET_VIEW, P.ASSET_STATUS, P.ASSET_EXPORT, P.REPORTS_VIEW, P.TICKET_CREATE, P.SERVICE_VIEW,
              P.QA_VERIFY, P.QA_HOLD, P.PM_MANAGE, P.CONTRACT_VIEW, P.INCIDENT_MANAGE, P.ATTACH_UPLOAD, P.ALERTS_VIEW,
              P.STOCK_VIEW},
    Role.AUDITOR: {P.ASSET_VIEW, P.ASSET_EXPORT, P.FINANCE_VIEW, P.PERSONAL_VIEW, P.AUDIT_VIEW,
                   P.REPORTS_VIEW, P.SERVICE_VIEW, P.CONTRACT_VIEW, P.ALERTS_VIEW, P.GRN_VIEW, P.STOCK_VIEW},
}

# Which assets a role may see at all.
SCOPE_ALL = {Role.ADMIN, Role.STORE, Role.FINANCE, Role.AUDITOR, Role.PLANNER, Role.QA}
SCOPE_CLASS = {Role.BIOMED: AssetClass.MEDICAL, Role.IT: AssetClass.IT}
SCOPE_DEPARTMENT = {Role.INCHARGE, Role.STAFF}

# Field groups for column-level visibility and editing.
FINANCE_FIELDS = {"cost", "po_number", "invoice_number", "invoice_date", "purchase_date",
                  "funding_source", "useful_life_years", "supplier_id"}
PERSONAL_FIELDS = {"custodian", "assigned_user"}
TECH_FIELDS = {"make_id", "model_id", "serial_no", "installation_date", "warranty_start", "warranty_end",
               "criticality", "rfid", "computer_name", "configuration", "regulatory_number", "remarks",
               "sub_category_id"}


def role() -> Role | None:
    return current_user.role_enum if current_user.is_authenticated else None


def has_permission(user, perm: P | str) -> bool:
    """Permission check for a given user (services use this; templates and routes use can())."""
    return user is not None and P(perm) in ROLE_PERMISSIONS.get(user.role_enum, set())


def can(perm: P | str) -> bool:
    r = role()
    return r is not None and P(perm) in ROLE_PERMISSIONS.get(r, set())


def refuse(reason: str = "permission", **context):
    """Write the refusal to the audit trail, then stop with 403 (FR-03 AC)."""
    from .extensions import db
    from .services import audit
    db.session.rollback()
    audit.log("access.denied", summary=reason, context=context, commit=True)
    abort(403)


def require(*perms: P):
    """Route decorator: every listed permission is needed."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                from .extensions import login_manager
                return login_manager.unauthorized()
            missing = [p for p in perms if not can(p)]
            if missing:
                refuse("missing permission: " + ", ".join(missing))
            return fn(*args, **kwargs)
        return wrapper
    return deco


# --------------------------------------------------------------------------- row scope

def scope_assets(stmt, user=None):
    """Restrict a SELECT on Asset to what this user may see."""
    user = user or current_user
    r = user.role_enum
    if r in SCOPE_ALL:
        return stmt
    if r in SCOPE_CLASS:
        cls = SCOPE_CLASS[r].value
        return stmt.where(Asset.category_id.in_(select(Category.id).where(Category.asset_class == cls)))
    if r in SCOPE_DEPARTMENT:
        ids = user.department_ids
        return stmt.where(Asset.department_id.in_(ids)) if ids else stmt.where(false())
    return stmt.where(false())


def can_see_asset(asset: Asset, user=None) -> bool:
    user = user or current_user
    r = user.role_enum
    if not can(P.ASSET_VIEW):
        return False
    if r in SCOPE_ALL:
        return True
    if r in SCOPE_CLASS:
        return asset.category is not None and asset.category.asset_class == SCOPE_CLASS[r].value
    if r in SCOPE_DEPARTMENT:
        return asset.department_id in user.department_ids
    return False


def visible_departments_filter(column, user=None):
    """For dashboards: limit department-level aggregates."""
    user = user or current_user
    if user.role_enum in SCOPE_DEPARTMENT:
        return column.in_(user.department_ids or {-1})
    return None


def hidden_fields() -> set[str]:
    hidden = set()
    if not can(P.FINANCE_VIEW):
        hidden |= FINANCE_FIELDS
    if not can(P.PERSONAL_VIEW):
        hidden |= PERSONAL_FIELDS
    return hidden


def editable_fields() -> set[str]:
    """Register fields the current user may change on an asset they can see."""
    from .services.assets import ALL_EDIT_FIELDS
    if can(P.ASSET_EDIT):
        return set(ALL_EDIT_FIELDS)
    fields = set()
    if can(P.ASSET_EDIT_TECH):
        fields |= TECH_FIELDS | (PERSONAL_FIELDS if can(P.PERSONAL_VIEW) else set())
    if can(P.ASSET_EDIT_FINANCE):
        fields |= FINANCE_FIELDS
    return fields


def safe_next_url(target: str | None) -> str | None:
    """FR-01: only return to pages inside the portal."""
    if not target:
        return None
    host = urlparse(request.host_url)
    test = urlparse(urljoin(request.host_url, target))
    if test.scheme in ("http", "https") and test.netloc == host.netloc and target.startswith("/") \
            and not target.startswith("//") and "\\" not in target:
        return target
    return None


def or_search(columns, term: str):
    """Case-insensitive 'contains' over several columns; % and _ in the term are literal."""
    from sqlalchemy import func
    t = term.strip().lower()
    return or_(*[func.lower(c).contains(t, autoescape=True) for c in columns])
