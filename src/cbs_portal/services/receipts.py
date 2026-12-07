"""Vendor receipts: payments a vendor made to CBS, recorded by hand. Never deleted, only voided."""

import uuid
from datetime import UTC, date, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cbs_portal.models.banking import BankAccount
from cbs_portal.models.identity import User
from cbs_portal.models.money import VendorReceipt
from cbs_portal.models.vendors import Vendor
from cbs_portal.security.errors import NotFound
from cbs_portal.services import audit, workflow
from cbs_portal.services.money import (
    RECEIPT_READERS,
    RECEIPT_WRITERS,
    account_snapshot,
    clean_reason,
    next_number,
    parse_amount,
    require,
    usable_company_account,
)

ENTITY = "VENDOR_PAYMENT"
METHODS = ("ACH", "WIRE", "CHECK", "CARD", "CASH", "OTHER")


def get_receipt(db: Session, actor: User, receipt_id: uuid.UUID) -> VendorReceipt:
    require(actor, RECEIPT_READERS)
    receipt = db.get(VendorReceipt, receipt_id)
    if receipt is None:
        raise NotFound()
    return receipt


def list_receipts(db: Session, actor: User, status: str | None = None) -> list[VendorReceipt]:
    require(actor, RECEIPT_READERS)
    stmt = select(VendorReceipt)
    if status:
        stmt = stmt.where(VendorReceipt.status == status)
    return list(db.scalars(stmt.order_by(VendorReceipt.recorded_at.desc())).all())


def record_receipt(
    db: Session,
    *,
    actor: User,
    vendor_id: uuid.UUID | None,
    project_id: uuid.UUID | None,
    amount: str,
    currency: str,
    received_on: date,
    method: str,
    received_into_account_id: uuid.UUID | None,
    paid_from_account_id: uuid.UUID | None,
    external_reference: str | None,
) -> VendorReceipt:
    require(actor, RECEIPT_WRITERS)
    vendor = db.get(Vendor, vendor_id) if vendor_id else None
    if vendor is None:
        raise ValueError("Choose a vendor")
    value = parse_amount(amount)
    currency = (currency or "").strip().upper()
    if len(currency) != 3:
        raise ValueError("Enter a three-letter currency code, for example USD")
    if method not in METHODS:
        raise ValueError("Choose how the money was sent")
    received_into = usable_company_account(db, received_into_account_id, currency)
    paid_from = None
    if paid_from_account_id:
        paid_from = db.get(BankAccount, paid_from_account_id)
        if (paid_from is None or paid_from.owner_type != "VENDOR"
                or paid_from.owner_vendor_id != vendor.id or paid_from.status != "ACTIVE"):
            raise ValueError("The paying account must be one of this vendor's active accounts")
    reference = (external_reference or "").strip() or None
    if reference and db.scalar(select(VendorReceipt.id).where(
            VendorReceipt.vendor_id == vendor.id,
            VendorReceipt.external_reference == reference)):
        raise ValueError("This bank reference is already recorded for this vendor")

    receipt = VendorReceipt(
        receipt_number=next_number(db, "receipt_number_seq", "RCPT", date.today().year),
        vendor_id=vendor.id,
        project_id=project_id,
        amount=value,
        currency=currency,
        received_on=received_on,
        recorded_at=datetime.now(UTC),
        recorded_by=actor.id,
        method=method,
        received_into_account_id=received_into.id,
        paid_from_account_id=paid_from.id if paid_from else None,
        bank_snapshot={
            "received_into": account_snapshot(db, received_into),
            "paid_from": account_snapshot(db, paid_from) if paid_from else None,
        },
        external_reference=reference,
        status="RECORDED",
    )
    try:
        with db.begin_nested():
            db.add(receipt)
            db.flush()
    except IntegrityError as exc:
        raise ValueError("This bank reference is already recorded for this vendor") from exc
    workflow.record_transition(db, entity_type=ENTITY, entity_id=receipt.id, from_status=None,
                               to_status="RECORDED", actor=actor)
    audit.record(db, actor=actor, action="RECEIPT_RECORDED", entity_type=ENTITY,
                 entity_id=receipt.id, after={"number": receipt.receipt_number,
                                              "amount": str(value), "currency": currency})
    return receipt


def reconcile(db: Session, *, actor: User, receipt_id: uuid.UUID) -> VendorReceipt:
    require(actor, RECEIPT_WRITERS)
    receipt = db.get(VendorReceipt, receipt_id)
    if receipt is None:
        raise NotFound()
    if receipt.status != "RECORDED":
        raise ValueError("Only a recorded receipt can be reconciled")
    receipt.status = "RECONCILED"
    receipt.reconciled_at = datetime.now(UTC)
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=receipt.id,
                               from_status="RECORDED", to_status="RECONCILED", actor=actor)
    audit.record(db, actor=actor, action="RECEIPT_RECONCILED", entity_type=ENTITY,
                 entity_id=receipt.id)
    return receipt


def void(db: Session, *, actor: User, receipt_id: uuid.UUID, reason: str) -> VendorReceipt:
    require(actor, RECEIPT_WRITERS)
    receipt = db.get(VendorReceipt, receipt_id)
    if receipt is None:
        raise NotFound()
    if receipt.status == "VOIDED":
        raise ValueError("This receipt is already voided")
    reason = clean_reason(reason)
    previous = receipt.status
    receipt.status = "VOIDED"
    receipt.void_reason = reason
    receipt.voided_at = datetime.now(UTC)
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=receipt.id,
                               from_status=previous, to_status="VOIDED", actor=actor,
                               comment=reason)
    audit.record(db, actor=actor, action="RECEIPT_VOIDED", entity_type=ENTITY,
                 entity_id=receipt.id, reason=reason, before={"status": previous})
    return receipt
