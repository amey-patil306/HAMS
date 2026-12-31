"""EAMS FRS FR-4.6 / 4.7: telemetry ingest from IoT / SCADA / BMS gateways, persistent-threshold rules.

Gateways post readings with an API key. Readings whose metric is a meter (hours, cycles, km) feed the
meter ledger, so meter-based PM and Units-of-Production depreciation use them. Every other metric is
stored as telemetry and checked against the rules for the asset or its model: a breach opens only when
the last N readings are all outside the limits (so one spike does not raise anything), and clears when
a reading comes back inside. A rule can raise an alert, or open a draft (pending-approval) breakdown
ticket for planner triage."""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import or_, select

from ..extensions import db
from ..models import (METER_KINDS, ApiKey, Asset, AssetStatus, Priority, TelemetryBreach, TelemetryReading,
                      TelemetryRule)
from ..models.mixins import utcnow
from .common import RuleError

METRIC_RE = re.compile(r"^[a-z][a-z0-9_]{0,29}$")
RULE_ACTIONS = {"alert": "Raise an alert", "work_order": "Open a draft breakdown ticket"}
MAX_BATCH = 500
KEY_PREFIX = "hams_"


# ----------------------------------------------------------------------------- API keys

def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def issue_key(name: str, *, user_id: int | None) -> tuple[ApiKey, str]:
    """Create a key. The plain key is returned once and never stored."""
    name = " ".join((name or "").split())
    if len(name) < 3:
        raise RuleError({"name": "Name the gateway or system that will use this key."})
    plain = KEY_PREFIX + secrets.token_urlsafe(32)
    k = ApiKey(name=name[:100], prefix=plain[:12], key_hash=_hash(plain), scopes="telemetry", active=True,
               created_by_id=user_id)
    db.session.add(k)
    db.session.flush()
    return k, plain


def revoke_key(k: ApiKey) -> None:
    if not k.active:
        raise RuleError("This key is already revoked.")
    k.active, k.revoked_at = False, utcnow()


def authenticate(header: str | None) -> ApiKey | None:
    if not header or not header.startswith("Bearer "):
        return None
    plain = header[7:].strip()
    if not plain.startswith(KEY_PREFIX) or len(plain) > 100:
        return None
    k = db.session.execute(select(ApiKey).where(ApiKey.key_hash == _hash(plain))).scalars().first()
    if k is None or not k.active or not secrets.compare_digest(k.key_hash, _hash(plain)):
        return None
    k.last_used_at = utcnow()
    return k


# ----------------------------------------------------------------------------- rules

def _num(raw, field) -> Decimal | None:
    if raw in (None, ""):
        return None
    try:
        v = Decimal(str(raw).strip())
    except InvalidOperation:
        raise RuleError({field: "Enter a number."}) from None
    if not v.is_finite():
        raise RuleError({field: "Enter a number."})
    return v


def save_rule(rule: TelemetryRule | None, data: dict) -> TelemetryRule:
    metric = (data.get("metric") or "").strip().lower()
    if not METRIC_RE.match(metric):
        raise RuleError({"metric": "Use a short lower-case name such as temperature or vibration_mm_s."})
    if metric in METER_KINDS:
        raise RuleError({"metric": "Meters (hours, cycles, km) drive PM plans; set a threshold on another metric."})
    lo, hi = _num(data.get("min_value"), "min_value"), _num(data.get("max_value"), "max_value")
    if lo is None and hi is None:
        raise RuleError("Set a lower limit, an upper limit, or both.")
    if lo is not None and hi is not None and lo >= hi:
        raise RuleError({"max_value": "The upper limit must be above the lower limit."})
    try:
        n = int(data.get("persist_count") or 3)
    except ValueError:
        raise RuleError({"persist_count": "Enter a whole number."}) from None
    if not 1 <= n <= 100:
        raise RuleError({"persist_count": "Between 1 and 100 consecutive readings."})
    model_id = int(data["model_id"]) if str(data.get("model_id") or "").isdigit() else None
    asset_id = int(data["asset_id"]) if str(data.get("asset_id") or "").isdigit() else None
    if (model_id is None) == (asset_id is None):
        raise RuleError("Apply the rule to one asset model, or to one asset.")
    action = data.get("action") or "alert"
    if action not in RULE_ACTIONS:
        raise RuleError({"action": "Choose what happens on a breach."})
    priority = data.get("priority") or Priority.HIGH.value
    if priority not in {p.value for p in Priority}:
        raise RuleError({"priority": "Choose a priority."})
    name = " ".join((data.get("name") or "").split())
    if len(name) < 3:
        raise RuleError({"name": "Name the rule."})
    rule = rule or TelemetryRule()
    rule.name, rule.metric, rule.min_value, rule.max_value = name[:120], metric, lo, hi
    rule.persist_count, rule.model_id, rule.asset_id, rule.action, rule.priority = n, model_id, asset_id, action, priority
    rule.active = data.get("active", "1") in ("1", "on", True, "true")
    db.session.add(rule)
    db.session.flush()
    return rule


def rules_for(asset: Asset, metric: str) -> list[TelemetryRule]:
    conds = [TelemetryRule.asset_id == asset.id]
    if asset.model_id:
        conds.append(TelemetryRule.model_id == asset.model_id)
    return list(db.session.execute(select(TelemetryRule).where(TelemetryRule.active.is_(True), TelemetryRule.metric == metric,
                                                               or_(*conds)).order_by(TelemetryRule.id)).scalars())


def _outside(rule: TelemetryRule, v: Decimal) -> bool:
    return (rule.min_value is not None and v < rule.min_value) or (rule.max_value is not None and v > rule.max_value)


def open_breach(rule: TelemetryRule, asset: Asset) -> TelemetryBreach | None:
    return db.session.execute(select(TelemetryBreach).where(TelemetryBreach.rule_id == rule.id,
                                                            TelemetryBreach.asset_id == asset.id,
                                                            TelemetryBreach.status == "open")).scalars().first()


def evaluate(asset: Asset, metric: str) -> list[TelemetryBreach]:
    """Re-check the rules for one asset metric after new readings. Returns breaches opened now."""
    opened = []
    for rule in rules_for(asset, metric):
        recent = list(db.session.execute(
            select(TelemetryReading).where(TelemetryReading.asset_id == asset.id, TelemetryReading.metric == metric)
            .order_by(TelemetryReading.at.desc(), TelemetryReading.id.desc()).limit(rule.persist_count)).scalars())
        if not recent:
            continue
        latest = recent[0]
        current = open_breach(rule, asset)
        if current is not None:
            if _outside(rule, latest.value):
                current.last_value, current.last_at = latest.value, latest.at
            else:
                current.status, current.cleared_at = "cleared", latest.at
            continue
        if len(recent) == rule.persist_count and all(_outside(rule, r.value) for r in recent):
            b = TelemetryBreach(rule_id=rule.id, asset_id=asset.id, started_at=recent[-1].at, last_value=latest.value,
                                last_at=latest.at, status="open")
            db.session.add(b)
            db.session.flush()
            if rule.action == "work_order":
                b.ticket_id = _draft_ticket(rule, asset, b)
            opened.append(b)
    return opened


def _draft_ticket(rule: TelemetryRule, asset: Asset, b: TelemetryBreach) -> int | None:
    """A breakdown ticket left pending approval, so a planner triages it (FR-4.7)."""
    from ..models import Ticket, TicketStatus
    from . import tickets
    if asset.status in (AssetStatus.DISPOSED.value, AssetStatus.CONDEMNED.value, AssetStatus.MISSING.value):
        return None
    live = db.session.execute(select(Ticket).where(Ticket.asset_id == asset.id, Ticket.source == "telemetry",
                                                   Ticket.status != TicketStatus.CLOSED.value)).scalars().first()
    if live is not None:
        return live.id
    try:
        t = tickets.create(asset, problem=f"Telemetry: {rule.name} — {rule.metric} {b.last_value.normalize():f} outside "
                                          f"{rule.limits_label} for {rule.persist_count} readings",
                           priority=rule.priority, user_id=None, source="telemetry")
    except RuleError:
        return None
    return t.id


# ----------------------------------------------------------------------------- ingest

def _parse_at(raw) -> datetime:
    if raw in (None, ""):
        return utcnow()
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise RuleError(f"'{raw}' is not an ISO-8601 time.") from None
    if at.tzinfo is None:
        raise RuleError("Times must carry a UTC offset, e.g. 2026-12-31T10:15:00+05:30.")
    at = at.astimezone(timezone.utc)
    if at > utcnow() + timedelta(minutes=5):
        raise RuleError("A reading cannot be in the future.")
    if at < utcnow() - timedelta(days=30):
        raise RuleError("Readings older than 30 days are not accepted.")
    return at


def _find_asset(item: dict) -> Asset:
    tag = str(item.get("asset") or item.get("asset_tag") or "").strip()
    if not tag:
        raise RuleError("Each reading needs 'asset' (the asset tag).")
    a = db.session.execute(select(Asset).where(Asset.tag == tag)).scalars().first()
    if a is None:
        raise RuleError(f"No asset with tag {tag[:40]}.")
    if a.status == AssetStatus.DISPOSED.value:
        raise RuleError(f"{a.tag} is disposed.")
    return a


def ingest(items, *, key: ApiKey | None) -> dict:
    """Store a batch. Each item: {asset, metric, value, unit?, at?}. Bad items are reported, good ones kept."""
    from . import meters
    if not isinstance(items, list) or not items:
        raise RuleError("Send a JSON list of readings, or {\"readings\": [...]}.")
    if len(items) > MAX_BATCH:
        raise RuleError(f"At most {MAX_BATCH} readings per request.")
    accepted, errors, touched, opened = 0, [], set(), []
    for i, item in enumerate(items):
        try:
            if not isinstance(item, dict):
                raise RuleError("Each reading must be an object.")
            a = _find_asset(item)
            metric = str(item.get("metric") or "").strip().lower()
            if not METRIC_RE.match(metric):
                raise RuleError("'metric' must be a short lower-case name.")
            value = _num(item.get("value"), "value")
            if value is None:
                raise RuleError("'value' is required.")
            at = _parse_at(item.get("at"))
            with db.session.begin_nested():
                if metric in METER_KINDS:
                    meters.record(a, metric, value, user_id=None, source="api", at=at,
                                  note=f"via {key.name}" if key else None)
                else:
                    unit = str(item.get("unit") or "").strip()[:15] or None
                    db.session.add(TelemetryReading(asset_id=a.id, metric=metric, value=value, unit=unit, at=at,
                                                    api_key_id=key.id if key else None))
                    db.session.flush()
                    touched.add((a.id, metric))
            accepted += 1
        except RuleError as e:
            errors.append({"index": i, "error": str(e)})
    for asset_id, metric in sorted(touched):
        opened += evaluate(db.session.get(Asset, asset_id), metric)
    return {"accepted": accepted, "rejected": len(errors), "errors": errors[:50],
            "breaches_opened": [{"asset": b.asset.tag, "rule": b.rule.name, "ticket": b.ticket.number if b.ticket else None}
                                for b in opened]}


def latest_by_metric(asset: Asset) -> list[dict]:
    seen, out = set(), []
    rows = db.session.execute(select(TelemetryReading).where(TelemetryReading.asset_id == asset.id)
                              .order_by(TelemetryReading.at.desc()).limit(500)).scalars()
    for r in rows:
        if r.metric not in seen:
            seen.add(r.metric)
            out.append({"metric": r.metric, "value": r.value, "unit": r.unit, "at": r.at})
    return sorted(out, key=lambda d: d["metric"])


def history(asset: Asset, metric: str, limit: int = 100) -> list[TelemetryReading]:
    return list(db.session.execute(select(TelemetryReading).where(TelemetryReading.asset_id == asset.id,
                                                                  TelemetryReading.metric == metric)
                                   .order_by(TelemetryReading.at.desc()).limit(limit)).scalars())


def open_breaches(asset_ids=None) -> list[TelemetryBreach]:
    stmt = select(TelemetryBreach).where(TelemetryBreach.status == "open")
    if asset_ids is not None:
        stmt = stmt.where(TelemetryBreach.asset_id.in_(asset_ids))
    return list(db.session.execute(stmt.order_by(TelemetryBreach.started_at.desc())).scalars())
