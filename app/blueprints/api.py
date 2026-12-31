"""Machine REST API (EAMS FRS FR-4.6, Step 9 integration). Authenticated with a Bearer API key, no session
or cookies, CSRF-exempt because nothing here uses ambient browser credentials."""
from __future__ import annotations

from flask import Blueprint, jsonify, request

from ..extensions import csrf, db
from ..services import audit
from ..services import telemetry as svc
from ..services.common import RuleError

bp = Blueprint("api", __name__, url_prefix="/api/v1")
csrf.exempt(bp)


def _error(status: int, message: str):
    return jsonify({"error": message}), status


@bp.post("/telemetry")
def telemetry():
    key = svc.authenticate(request.headers.get("Authorization"))
    if key is None:
        db.session.rollback()
        with audit.system_actor("api"):
            audit.log("api.denied", summary="telemetry: missing or invalid API key",
                      context={"ip": request.remote_addr}, commit=True)
        return _error(401, "A valid API key is required (Authorization: Bearer <key>).")
    body = request.get_json(silent=True)
    items = body.get("readings") if isinstance(body, dict) else body
    try:
        with audit.system_actor(f"api:{key.name}"):
            result = svc.ingest(items, key=key)
            db.session.commit()
    except RuleError as e:
        db.session.rollback()
        return _error(400, str(e))
    return jsonify(result), (200 if result["rejected"] == 0 else 207)


@bp.errorhandler(413)
def too_large(_e):
    return _error(413, "Request too large.")
