"""Attachments: PDF, PNG or JPG files kept with an invoice, a vendor receipt or a contractor payout.

Rules: the file type is read from its first bytes (the name and the browser's claim are ignored),
the size is capped, the SHA-256 is stored and checked on download, and storage keys are generated
by the server. Who may upload or download follows the owning record's rules.
"""

import hashlib
import re
import uuid
from pathlib import PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.attachments import Attachment
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import Invoice
from cbs_portal.models.money import ContractorPayout, VendorReceipt
from cbs_portal.security.errors import NotFound
from cbs_portal.services import audit, invoices
from cbs_portal.services.money import (
    PAYOUT_READERS,
    PAYOUT_WRITERS,
    RECEIPT_READERS,
    RECEIPT_WRITERS,
    require,
    roles_of,
)
from cbs_portal.services.storage import LocalStorage

INVOICE = "INVOICE"
VENDOR_PAYMENT = "VENDOR_PAYMENT"
CONTRACTOR_PAYMENT = "CONTRACTOR_PAYMENT"
ENTITY_TYPES = (INVOICE, VENDOR_PAYMENT, CONTRACTOR_PAYMENT)
INVOICE_VIEWERS = frozenset({Role.INTERNAL, Role.FINANCE, Role.APPROVER, Role.ADMIN})

_EXTENSIONS = {"application/pdf": ".pdf", "image/png": ".png", "image/jpeg": ".jpg"}


def detect_type(data: bytes) -> str | None:
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return None


def _size_text(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n // (1024 * 1024)} MB"
    if n >= 1024:
        return f"{n // 1024} KB"
    return f"{n} bytes"


def clean_filename(name: str | None) -> str:
    base = PurePosixPath((name or "").replace("\\", "/")).name
    base = re.sub(r"[\x00-\x1f\x7f]", "", base).strip()[:255]
    return base or "attachment"


def _target(db: Session, entity_type: str, entity_id: uuid.UUID):
    model = {INVOICE: Invoice, VENDOR_PAYMENT: VendorReceipt,
             CONTRACTOR_PAYMENT: ContractorPayout}.get(entity_type)
    if model is None:
        raise NotFound()
    record = db.get(model, entity_id)
    if record is None:
        raise NotFound()
    return record


def can_read(db: Session, actor: User, entity_type: str, entity_id: uuid.UUID) -> bool:
    roles = roles_of(actor)
    if entity_type == INVOICE:
        invoice = db.get(Invoice, entity_id)
        return invoice is not None and (invoice.user_id == actor.id or bool(roles & INVOICE_VIEWERS))
    if entity_type == VENDOR_PAYMENT:
        return bool(roles & RECEIPT_READERS)
    if entity_type == CONTRACTOR_PAYMENT:
        return bool(roles & PAYOUT_READERS)
    return False


def can_upload(db: Session, actor: User, entity_type: str, entity_id: uuid.UUID) -> bool:
    """True when the actor may attach a file to this record right now (no exception raised)."""
    roles = roles_of(actor)
    if entity_type == INVOICE:
        invoice = db.get(Invoice, entity_id)
        return (invoice is not None and invoice.user_id == actor.id
                and invoice.status in invoices.EDITABLE_STATUSES)
    if entity_type == VENDOR_PAYMENT:
        receipt = db.get(VendorReceipt, entity_id)
        return bool(roles & RECEIPT_WRITERS) and receipt is not None and receipt.status != "VOIDED"
    if entity_type == CONTRACTOR_PAYMENT:
        return bool(roles & PAYOUT_WRITERS) and db.get(ContractorPayout, entity_id) is not None
    return False


def check_upload(db: Session, actor: User, entity_type: str, entity_id: uuid.UUID) -> None:
    """Raise Forbidden/NotFound/ValueError when the actor may not attach a file to this record now."""
    if entity_type == INVOICE:
        invoice = _target(db, entity_type, entity_id)
        if invoice.user_id != actor.id:
            raise NotFound()
        if invoice.status not in invoices.EDITABLE_STATUSES:
            raise ValueError("Files can be added only while the invoice is still editable.")
    elif entity_type == VENDOR_PAYMENT:
        require(actor, RECEIPT_WRITERS)
        if _target(db, entity_type, entity_id).status == "VOIDED":
            raise ValueError("Files cannot be added to a voided receipt.")
    elif entity_type == CONTRACTOR_PAYMENT:
        require(actor, PAYOUT_WRITERS)
        _target(db, entity_type, entity_id)
    else:
        raise NotFound()


def upload(db: Session, *, actor: User, entity_type: str, entity_id: uuid.UUID, filename: str | None,
           data: bytes, max_bytes: int, storage: LocalStorage) -> Attachment:
    check_upload(db, actor, entity_type, entity_id)
    if not data:
        raise ValueError("The file is empty.")
    if len(data) > max_bytes:
        raise ValueError(f"The file is larger than {_size_text(max_bytes)}.")
    content_type = detect_type(data)
    if content_type is None:
        raise ValueError("Only PDF, PNG or JPG files can be attached.")

    digest = hashlib.sha256(data).hexdigest()
    key = f"{entity_type.lower()}/{entity_id}/{uuid.uuid4().hex}{_EXTENSIONS[content_type]}"
    storage.put(key, data)
    attachment = Attachment(
        entity_type=entity_type, entity_id=entity_id, storage_key=key,
        original_filename=clean_filename(filename), content_type=content_type,
        size_bytes=len(data), sha256=digest, uploaded_by=actor.id,
    )
    db.add(attachment)
    db.flush()
    audit.record(db, actor=actor, action="ATTACHMENT_UPLOADED", entity_type=entity_type,
                 entity_id=entity_id,
                 after={"attachment": str(attachment.id), "filename": attachment.original_filename,
                        "content_type": content_type, "size_bytes": len(data), "sha256": digest})
    return attachment


def list_for(db: Session, entity_type: str, entity_id: uuid.UUID) -> list[Attachment]:
    """No access check: callers render this only on a page the viewer is already allowed to see."""
    return list(db.scalars(select(Attachment).where(
        Attachment.entity_type == entity_type, Attachment.entity_id == entity_id)
        .order_by(Attachment.uploaded_at)).all())


def download(db: Session, *, actor: User, attachment_id: uuid.UUID,
             storage: LocalStorage) -> tuple[Attachment, bytes]:
    attachment = db.get(Attachment, attachment_id)
    # Not visible and missing look the same, so the id cannot be used to probe for files.
    if attachment is None or not can_read(db, actor, attachment.entity_type, attachment.entity_id):
        raise NotFound()
    data = storage.get(attachment.storage_key)
    if hashlib.sha256(data).hexdigest() != attachment.sha256:
        raise RuntimeError("The stored file does not match its recorded checksum.")
    audit.record(db, actor=actor, action="ATTACHMENT_DOWNLOADED",
                 entity_type=attachment.entity_type, entity_id=attachment.entity_id,
                 after={"attachment": str(attachment.id), "filename": attachment.original_filename})
    return attachment, data
