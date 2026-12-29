"""FR-08 attachments: PDF, JPG, PNG up to 10 MB. The file type is checked from its content,
not its name. Files follow the permissions of the record they belong to. A replaced file
keeps its earlier version."""
from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

from flask import current_app
from sqlalchemy import select

from ..extensions import db
from ..models import Asset, Attachment, Contract, Disposal, Incident, Ticket, WorkOrder
from .common import RuleError

MAX_BYTES = 10 * 1024 * 1024
KINDS = {"invoice": "Invoice", "warranty": "Warranty card", "manual": "Manual", "certificate": "Certificate",
         "contract": "Contract", "photo": "Photo", "report": "Service report", "other": "Other"}
ENTITY_MODELS = {"asset": Asset, "ticket": Ticket, "work_order": WorkOrder, "contract": Contract,
                 "incident": Incident, "disposal": Disposal}


def sniff(data: bytes) -> tuple[str, str] | None:
    if data.startswith(b"%PDF-"):
        return "application/pdf", ".pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    return None


def storage_dir() -> Path:
    p = Path(current_app.config["INSTANCE_DIR"]) / "uploads"
    p.mkdir(parents=True, exist_ok=True)
    return p


def save(file_storage, *, entity_type: str, entity_id: int, kind: str, user_id: int | None,
         replaces_id: int | None = None) -> Attachment:
    if entity_type not in ENTITY_MODELS:
        raise RuleError("Unknown record type.")
    if kind not in KINDS:
        raise RuleError("Choose what the document is.")
    if not file_storage or not file_storage.filename:
        raise RuleError("Choose a file.")
    data = file_storage.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise RuleError("Files can be at most 10 MB.")
    if not data:
        raise RuleError("The file is empty.")
    kind_info = sniff(data)
    if kind_info is None:
        raise RuleError("Only PDF, JPG and PNG files are accepted.")
    mime, ext = kind_info
    old = None
    if replaces_id:
        old = db.session.get(Attachment, replaces_id)
        if old is None or old.entity_type != entity_type or old.entity_id != entity_id or old.superseded_by_id:
            raise RuleError("The file to replace was not found.")
    stored = f"{uuid.uuid4().hex}{ext}"
    (storage_dir() / stored).write_bytes(data)
    name = Path(file_storage.filename).name[:200]
    att = Attachment(entity_type=entity_type, entity_id=entity_id, kind=kind if not old else old.kind,
                     filename=name, stored_name=stored, mime=mime, size=len(data),
                     sha256=hashlib.sha256(data).hexdigest(), version=(old.version + 1) if old else 1,
                     uploaded_by_id=user_id)
    db.session.add(att)
    db.session.flush()
    if old is not None:
        old.superseded_by_id = att.id
    return att


def for_entity(entity_type: str, entity_id: int) -> list[Attachment]:
    return list(db.session.execute(select(Attachment).where(Attachment.entity_type == entity_type,
                                                            Attachment.entity_id == entity_id)
                                   .order_by(Attachment.kind, Attachment.version.desc())).scalars())


def owning_asset(att: Attachment) -> Asset | None:
    obj = db.session.get(ENTITY_MODELS[att.entity_type], att.entity_id)
    if obj is None:
        return None
    if isinstance(obj, Asset):
        return obj
    return getattr(obj, "asset", None)


def file_path(att: Attachment) -> Path:
    return storage_dir() / att.stored_name
