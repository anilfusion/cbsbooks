"""Bank accounts for the company, contractors and vendors.

Account numbers, routing numbers and IBANs are stored encrypted only. The last four digits of
the account number are kept in plain text so screens can show a masked value.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from cbs_portal.db import Base


class BankAccount(Base):
    __tablename__ = "bank_accounts"
    __table_args__ = (
        CheckConstraint(
            "owner_type IN ('COMPANY', 'CONTRACTOR', 'VENDOR')", name="ck_bank_owner_type"
        ),
        CheckConstraint(
            "(owner_type = 'COMPANY' AND owner_user_id IS NULL AND owner_vendor_id IS NULL) OR "
            "(owner_type = 'CONTRACTOR' AND owner_user_id IS NOT NULL AND owner_vendor_id IS NULL) OR "
            "(owner_type = 'VENDOR' AND owner_vendor_id IS NOT NULL AND owner_user_id IS NULL)",
            name="ck_bank_owner_matches_type",
        ),
        CheckConstraint(
            "account_type IN ('CHECKING', 'SAVINGS', 'OTHER')", name="ck_bank_account_type"
        ),
        CheckConstraint(
            "verification_status IN ('PENDING_VERIFICATION', 'VERIFIED', 'REJECTED')",
            name="ck_bank_verification_status",
        ),
        CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="ck_bank_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    owner_type: Mapped[str] = mapped_column(String(20))
    owner_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    owner_vendor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("vendors.id"))
    label: Mapped[str] = mapped_column(String(100))
    bank_name: Mapped[str] = mapped_column(String(150))
    account_holder_name: Mapped[str] = mapped_column(String(200))
    account_type: Mapped[str] = mapped_column(String(20))
    country: Mapped[str] = mapped_column(String(2))
    currency: Mapped[str] = mapped_column(String(3))
    account_number_enc: Mapped[bytes] = mapped_column(LargeBinary)
    account_number_last4: Mapped[str] = mapped_column(String(4))
    routing_or_sort_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    iban_enc: Mapped[bytes | None] = mapped_column(LargeBinary)
    swift_bic: Mapped[str | None] = mapped_column(String(11))
    encryption_key_id: Mapped[str] = mapped_column(String(100))
    verification_status: Mapped[str] = mapped_column(
        String(25), server_default="PENDING_VERIFICATION"
    )
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    version: Mapped[int] = mapped_column(Integer, server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
