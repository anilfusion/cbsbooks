"""Contractor payouts: payments CBS made to a contractor against an approved invoice.

Flow: PLANNED (recorded before or as the bank payment is made) -> PAID (bank reference and the
paid date-time entered). When the paid amounts add up to the invoice net pay (total less TDS) the invoice becomes
PAID. A planned payout can be voided; a paid one cannot (it would need a reversal entry).
"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cbs_portal.models.banking import BankAccount
from cbs_portal.models.identity import User
from cbs_portal.models.invoices import Invoice
from cbs_portal.models.money import ContractorPayout
from cbs_portal.security.errors import NotFound
from cbs_portal.services import audit, workflow
from cbs_portal.services.money import (
    PAYOUT_READERS,
    PAYOUT_WRITERS,
    account_snapshot,
    clean_reason,
    next_number,
    parse_amount,
    require,
    usable_company_account,
)

ENTITY = "CONTRACTOR_PAYMENT"
METHODS = ("ACH", "WIRE", "CHECK", "OTHER")
LIVE_PAYOUT_STATUSES = ("PLANNED", "PAID")
PAYABLE_INVOICE_STATUSES = ("APPROVED", "PAYMENT_IN_PROGRESS")


def get_payout(db: Session, actor: User, payout_id: uuid.UUID) -> ContractorPayout:
    require(actor, PAYOUT_READERS)
    payout = db.get(ContractorPayout, payout_id)
    if payout is None:
        raise NotFound()
    return payout


def list_payouts(db: Session, actor: User, status: str | None = None) -> list[ContractorPayout]:
    require(actor, PAYOUT_READERS)
    stmt = select(ContractorPayout)
    if status:
        stmt = stmt.where(ContractorPayout.status == status)
    return list(db.scalars(stmt.order_by(ContractorPayout.planned_at.desc())).all())


def payouts_for_invoice(db: Session, invoice_id: uuid.UUID) -> list[ContractorPayout]:
    return list(db.scalars(select(ContractorPayout)
                           .where(ContractorPayout.invoice_id == invoice_id)
                           .order_by(ContractorPayout.planned_at)).all())


def balance_due(db: Session, invoice: Invoice) -> Decimal:
    used = db.scalar(select(func.coalesce(func.sum(ContractorPayout.amount), 0)).where(
        ContractorPayout.invoice_id == invoice.id,
        ContractorPayout.status.in_(LIVE_PAYOUT_STATUSES))) or Decimal(0)
    return Decimal(invoice.net_payable) - Decimal(used)


def _lock_invoice(db: Session, invoice_id: uuid.UUID) -> Invoice:
    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id)
                        .with_for_update(of=Invoice))
    if invoice is None:
        raise NotFound()
    return invoice


def _paid_account(db: Session, account_id: uuid.UUID | None, invoice: Invoice,
                  currency: str) -> BankAccount:
    account = db.get(BankAccount, account_id) if account_id else None
    if (account is None or account.owner_type != "CONTRACTOR"
            or account.owner_user_id != invoice.user_id):
        raise ValueError("Choose one of this contractor's accounts")
    if account.status != "ACTIVE" or account.verification_status != "VERIFIED":
        raise ValueError("That account must be verified and active before it can be paid")
    if account.currency != currency:
        raise ValueError(f"That account holds {account.currency}, not {currency}")
    return account


def plan_payout(
    db: Session,
    *,
    actor: User,
    invoice_id: uuid.UUID,
    amount: str,
    method: str,
    paid_from_account_id: uuid.UUID | None,
    paid_to_account_id: uuid.UUID | None,
) -> ContractorPayout:
    require(actor, PAYOUT_WRITERS)
    invoice = _lock_invoice(db, invoice_id)
    if invoice.status not in PAYABLE_INVOICE_STATUSES:
        raise ValueError("Only an approved invoice can be paid")
    value = parse_amount(amount)
    if method not in METHODS:
        raise ValueError("Choose how the money was sent")
    remaining = balance_due(db, invoice)
    if value > remaining:
        raise ValueError(f"That is more than the balance still due on this invoice ({remaining})")
    paid_from = usable_company_account(db, paid_from_account_id, invoice.currency)
    paid_to = _paid_account(db, paid_to_account_id, invoice, invoice.currency)

    payout = ContractorPayout(
        payment_number=next_number(db, "payment_number_seq", "PAY", date.today().year),
        invoice_id=invoice.id,
        user_id=invoice.user_id,
        amount=value,
        currency=invoice.currency,
        method=method,
        paid_from_account_id=paid_from.id,
        paid_to_account_id=paid_to.id,
        bank_snapshot={"paid_from": account_snapshot(db, paid_from),
                       "paid_to": account_snapshot(db, paid_to)},
        planned_at=datetime.now(UTC),
        status="PLANNED",
        recorded_by=actor.id,
    )
    db.add(payout)
    db.flush()
    if invoice.status == "APPROVED":
        invoice.status = "PAYMENT_IN_PROGRESS"
        invoice.version += 1
        workflow.record_transition(db, entity_type="INVOICE", entity_id=invoice.id,
                                   from_status="APPROVED", to_status="PAYMENT_IN_PROGRESS",
                                   actor=actor, comment=f"Payout {payout.payment_number} planned")
    workflow.record_transition(db, entity_type=ENTITY, entity_id=payout.id, from_status=None,
                               to_status="PLANNED", actor=actor)
    audit.record(db, actor=actor, action="PAYOUT_PLANNED", entity_type=ENTITY,
                 entity_id=payout.id, after={"number": payout.payment_number,
                                             "invoice": str(invoice.id), "amount": str(value)})
    return payout


def mark_paid(db: Session, *, actor: User, payout_id: uuid.UUID, paid_at: datetime,
              external_reference: str | None) -> ContractorPayout:
    require(actor, PAYOUT_WRITERS)
    payout = db.get(ContractorPayout, payout_id)
    if payout is None:
        raise NotFound()
    invoice = _lock_invoice(db, payout.invoice_id)
    if payout.status != "PLANNED":
        raise ValueError("Only a planned payout can be marked paid")
    if paid_at is None:
        raise ValueError("Enter the date and time the bank shows for this payment")
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=UTC)
    if paid_at > datetime.now(UTC):
        raise ValueError("The paid date and time cannot be in the future")
    payout.status = "PAID"
    payout.paid_at = paid_at
    payout.marked_paid_by = actor.id
    payout.external_reference = (external_reference or "").strip() or None
    db.flush()

    paid_rows = db.scalars(select(ContractorPayout).where(
        ContractorPayout.invoice_id == invoice.id,
        ContractorPayout.status == "PAID")).all()
    invoice.amount_paid = sum((Decimal(p.amount) for p in paid_rows), Decimal(0))
    if invoice.amount_paid == Decimal(invoice.net_payable):
        previous = invoice.status
        invoice.status = "PAID"
        invoice.paid_at = max(p.paid_at for p in paid_rows)
        workflow.record_transition(db, entity_type="INVOICE", entity_id=invoice.id,
                                   from_status=previous, to_status="PAID", actor=actor,
                                   comment="Paid in full")
    invoice.version += 1
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=payout.id,
                               from_status="PLANNED", to_status="PAID", actor=actor,
                               comment=payout.external_reference)
    audit.record(db, actor=actor, action="PAYOUT_PAID", entity_type=ENTITY, entity_id=payout.id,
                 after={"paid_at": paid_at.isoformat(), "invoice_paid": str(invoice.amount_paid)})
    return payout


def void(db: Session, *, actor: User, payout_id: uuid.UUID, reason: str) -> ContractorPayout:
    require(actor, PAYOUT_WRITERS)
    payout = db.get(ContractorPayout, payout_id)
    if payout is None:
        raise NotFound()
    invoice = _lock_invoice(db, payout.invoice_id)
    if payout.status != "PLANNED":
        raise ValueError("A paid payout cannot be voided. Record a correction instead.")
    reason = clean_reason(reason)
    payout.status = "VOIDED"
    payout.void_reason = reason
    payout.voided_at = datetime.now(UTC)
    db.flush()
    if invoice.status == "PAYMENT_IN_PROGRESS" and not payouts_for_invoice_live(db, invoice.id):
        invoice.status = "APPROVED"
        invoice.version += 1
        workflow.record_transition(db, entity_type="INVOICE", entity_id=invoice.id,
                                   from_status="PAYMENT_IN_PROGRESS", to_status="APPROVED",
                                   actor=actor, comment="Last planned payout voided")
    workflow.record_transition(db, entity_type=ENTITY, entity_id=payout.id,
                               from_status="PLANNED", to_status="VOIDED", actor=actor,
                               comment=reason)
    audit.record(db, actor=actor, action="PAYOUT_VOIDED", entity_type=ENTITY,
                 entity_id=payout.id, reason=reason)
    return payout


def payouts_for_invoice_live(db: Session, invoice_id: uuid.UUID) -> bool:
    return db.scalar(select(func.count()).select_from(ContractorPayout).where(
        ContractorPayout.invoice_id == invoice_id,
        ContractorPayout.status.in_(LIVE_PAYOUT_STATUSES))) > 0
