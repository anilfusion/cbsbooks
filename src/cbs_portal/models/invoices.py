"""Contractor invoices, their lines (hours or adjustments) and immutable revisions."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cbs_portal.db import Base
from cbs_portal.models.identity import User

INVOICE_STATUSES = (
    "DRAFT", "SUBMITTED", "RETURNED", "APPROVED", "PAYMENT_IN_PROGRESS",
    "PAID", "REJECTED", "CANCELLED",
)


class Invoice(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        CheckConstraint("period_end >= period_start", name="ck_invoice_period"),
        CheckConstraint("total_amount = subtotal + tax_amount", name="ck_invoice_total"),
        CheckConstraint("tds_amount >= 0 AND tds_amount <= subtotal", name="ck_invoice_tds"),
        CheckConstraint("net_payable = total_amount - tds_amount", name="ck_invoice_net"),
        CheckConstraint(
            "status IN ('DRAFT','SUBMITTED','RETURNED','APPROVED','PAYMENT_IN_PROGRESS',"
            "'PAID','REJECTED','CANCELLED')",
            name="ck_invoice_status",
        ),
        Index("ix_invoices_user_status", "user_id", "status"),
        Index("ix_invoices_status_submitted", "status", "submitted_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    invoice_number: Mapped[str] = mapped_column(String(30), unique=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    period_start: Mapped[date] = mapped_column(Date)
    period_end: Mapped[date] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3))
    subtotal: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    tax_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    total_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    # TDS is withheld from the subtotal; payouts pay net_payable (total less TDS).
    tds_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    net_payable: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    amount_paid: Mapped[Decimal] = mapped_column(Numeric(12, 2), server_default="0")
    status: Mapped[str] = mapped_column(String(30), server_default="DRAFT")
    current_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("approval_instances.id")
    )
    notes: Mapped[str | None] = mapped_column(Text)
    decision_comment: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    owner: Mapped[User] = relationship("User", foreign_keys=[user_id], lazy="joined")
    lines: Mapped[list["InvoiceLine"]] = relationship(
        back_populates="invoice",
        cascade="all, delete-orphan",
        order_by="InvoiceLine.line_no",
        lazy="selectin",
    )


class InvoiceLine(Base):
    __tablename__ = "invoice_lines"
    __table_args__ = (
        CheckConstraint("line_type IN ('TIMESHEET', 'ADJUSTMENT')", name="ck_line_type"),
        CheckConstraint(
            "line_type <> 'TIMESHEET' OR timesheet_entry_id IS NOT NULL",
            name="ck_line_entry_required",
        ),
        CheckConstraint("quantity > 0", name="ck_line_quantity"),
        CheckConstraint("amount >= 0", name="ck_line_amount"),
        UniqueConstraint("invoice_id", "line_no", name="uq_invoice_line_no"),
        # the "bill once" rule: an hour entry can sit on at most one invoice line
        Index(
            "uq_invoice_line_entry",
            "timesheet_entry_id",
            unique=True,
            postgresql_where=text("timesheet_entry_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("invoices.id", ondelete="CASCADE")
    )
    line_no: Mapped[int] = mapped_column(Integer)
    line_type: Mapped[str] = mapped_column(String(20))
    timesheet_entry_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("timesheet_entries.id")
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("projects.id"))
    work_date: Mapped[date | None] = mapped_column(Date)
    description: Mapped[str] = mapped_column(String(500))
    quantity: Mapped[Decimal] = mapped_column(Numeric(8, 2))
    unit_rate: Mapped[Decimal] = mapped_column(Numeric(10, 2))
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))

    invoice: Mapped[Invoice] = relationship(back_populates="lines")


class InvoiceRevision(Base):
    """Immutable snapshot written on create, every edit, submit and resubmit."""

    __tablename__ = "invoice_revisions"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('CREATED', 'EDITED', 'SUBMITTED', 'RESUBMITTED')",
            name="ck_revision_reason",
        ),
        UniqueConstraint("invoice_id", "revision_no", name="uq_invoice_revision_no"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("invoices.id", ondelete="CASCADE")
    )
    revision_no: Mapped[int] = mapped_column(Integer)
    snapshot: Mapped[dict] = mapped_column(JSONB)
    reason: Mapped[str] = mapped_column(String(20))
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
