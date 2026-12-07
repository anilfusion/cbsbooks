"""Contractor profile: one per user holding the CONTRACTOR role."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Numeric, String, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cbs_portal.db import Base
from cbs_portal.models.identity import User


class ContractorProfile(Base):
    __tablename__ = "contractor_profiles"
    __table_args__ = (
        CheckConstraint(
            "engagement_type IN ('FULL_TIME', 'PART_TIME', 'CONTRACT')",
            name="ck_contractor_engagement_type",
        ),
        CheckConstraint("status IN ('ACTIVE', 'ON_HOLD', 'ENDED')", name="ck_contractor_status"),
        CheckConstraint(
            "default_hourly_rate IS NULL OR default_hourly_rate >= 0",
            name="ck_contractor_rate_nonnegative",
        ),
        CheckConstraint(
            "end_date IS NULL OR end_date >= start_date", name="ck_contractor_dates"
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    employee_code: Mapped[str] = mapped_column(String(30), unique=True)
    legal_name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(30))
    address: Mapped[dict | None] = mapped_column(JSONB)
    engagement_type: Mapped[str] = mapped_column(String(20))
    default_hourly_rate: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    default_currency: Mapped[str] = mapped_column(String(3))
    manager_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), server_default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    user: Mapped[User] = relationship("User", foreign_keys=[user_id], lazy="joined")
