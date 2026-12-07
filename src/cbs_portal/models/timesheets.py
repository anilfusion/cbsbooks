"""Weekly timesheets (Monday to Sunday) and the hour entries on them."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cbs_portal.db import Base
from cbs_portal.models.identity import User
from cbs_portal.models.projects import Project


class Timesheet(Base):
    __tablename__ = "timesheets"
    __table_args__ = (
        UniqueConstraint("user_id", "week_start", name="uq_timesheet_user_week"),
        CheckConstraint("EXTRACT(ISODOW FROM week_start) = 1", name="ck_timesheet_monday"),
        CheckConstraint(
            "status IN ('DRAFT', 'SUBMITTED', 'APPROVED', 'REJECTED')",
            name="ck_timesheet_status",
        ),
        CheckConstraint("total_hours >= 0", name="ck_timesheet_hours_nonnegative"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    week_start: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), server_default="DRAFT")
    total_hours: Mapped[Decimal] = mapped_column(Numeric(5, 2), server_default="0")
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_comment: Mapped[str | None] = mapped_column(Text)
    current_instance_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("approval_instances.id")
    )
    version: Mapped[int] = mapped_column(server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    owner: Mapped[User] = relationship("User", foreign_keys=[user_id], lazy="joined")
    entries: Mapped[list["TimesheetEntry"]] = relationship(
        back_populates="timesheet",
        cascade="all, delete-orphan",
        order_by="(TimesheetEntry.work_date, TimesheetEntry.created_at)",
        lazy="selectin",
    )


class TimesheetEntry(Base):
    __tablename__ = "timesheet_entries"
    __table_args__ = (
        CheckConstraint("hours > 0 AND hours <= 24", name="ck_entry_hours_range"),
        CheckConstraint("length(btrim(task)) > 0", name="ck_entry_task_present"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    timesheet_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("timesheets.id", ondelete="CASCADE")
    )
    project_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("projects.id"))
    work_date: Mapped[date] = mapped_column(Date)
    hours: Mapped[Decimal] = mapped_column(Numeric(4, 2))
    billable: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    task: Mapped[str] = mapped_column(String(200))
    description: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    timesheet: Mapped[Timesheet] = relationship(back_populates="entries")
    project: Mapped[Project] = relationship(lazy="joined")
