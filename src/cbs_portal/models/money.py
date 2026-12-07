"""Money records. The app never moves money: these rows record what a team member did in the bank."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from cbs_portal.db import Base


class VendorReceipt(Base):
    """A payment a vendor made to CBS, recorded by hand after it reached the bank."""

    __tablename__ = "vendor_payments_received"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_receipt_amount_positive"),
        CheckConstraint(
            "method IN ('ACH', 'WIRE', 'CHECK', 'CARD', 'CASH', 'OTHER')",
            name="ck_receipt_method",
        ),
        CheckConstraint(
            "status IN ('RECORDED', 'RECONCILED', 'VOIDED')", name="ck_receipt_status"
        ),
        CheckConstraint(
            "status <> 'VOIDED' OR void_reason IS NOT NULL", name="ck_receipt_void_reason"
        ),
        # de-duplication: the same bank reference cannot be recorded twice for one vendor
        Index(
            "uq_receipt_vendor_reference",
            "vendor_id",
            "external_reference",
            unique=True,
            postgresql_where=text("external_reference IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    receipt_number: Mapped[str] = mapped_column(String(30), unique=True)
    vendor_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("vendors.id"))
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("projects.id"))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    received_on: Mapped[date] = mapped_column(Date)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    recorded_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    method: Mapped[str] = mapped_column(String(20))
    received_into_account_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bank_accounts.id"))
    paid_from_account_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("bank_accounts.id")
    )
    bank_snapshot: Mapped[dict] = mapped_column(JSONB)
    external_reference: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), server_default="RECORDED")
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    void_reason: Mapped[str | None] = mapped_column(Text)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ContractorPayout(Base):
    """A payment CBS made to a contractor against an invoice, recorded after the bank payment."""

    __tablename__ = "contractor_payments"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_payout_amount_positive"),
        CheckConstraint("method IN ('ACH', 'WIRE', 'CHECK', 'OTHER')", name="ck_payout_method"),
        CheckConstraint("status IN ('PLANNED', 'PAID', 'VOIDED')", name="ck_payout_status"),
        CheckConstraint(
            "status <> 'PAID' OR paid_at IS NOT NULL", name="ck_payout_paid_needs_time"
        ),
        CheckConstraint(
            "status <> 'VOIDED' OR void_reason IS NOT NULL", name="ck_payout_void_reason"
        ),
        Index("ix_payouts_invoice", "invoice_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    payment_number: Mapped[str] = mapped_column(String(30), unique=True)
    invoice_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("invoices.id"))
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3))
    method: Mapped[str] = mapped_column(String(20))
    paid_from_account_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bank_accounts.id"))
    paid_to_account_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("bank_accounts.id"))
    bank_snapshot: Mapped[dict] = mapped_column(JSONB)
    planned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    external_reference: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(20), server_default="PLANNED")
    recorded_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    marked_paid_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    void_reason: Mapped[str | None] = mapped_column(Text)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
