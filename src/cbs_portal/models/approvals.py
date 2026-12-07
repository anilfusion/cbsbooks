"""Approval chains (templates), the copy taken when an item is submitted (instances), and tasks."""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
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


class ApprovalTemplate(Base):
    __tablename__ = "approval_templates"
    __table_args__ = (
        CheckConstraint("entity_type IN ('TIMESHEET', 'INVOICE')", name="ck_template_entity_type"),
        CheckConstraint(
            "NOT is_default OR (contractor_user_id IS NULL AND project_id IS NULL)",
            name="ck_template_default_has_no_overrides",
        ),
        Index(
            "uq_approval_template_default",
            "entity_type",
            unique=True,
            postgresql_where=text("is_default"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    entity_type: Mapped[str] = mapped_column(String(20))
    is_default: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    contractor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"))
    project_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("projects.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    steps: Mapped[list["ApprovalStep"]] = relationship(
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="ApprovalStep.step_no",
        lazy="selectin",
    )


class ApprovalStep(Base):
    __tablename__ = "approval_steps"
    __table_args__ = (
        CheckConstraint("step_no >= 1", name="ck_step_no_positive"),
        CheckConstraint("decision_rule IN ('ANY', 'ALL')", name="ck_step_rule"),
        UniqueConstraint("template_id", "step_no", name="uq_step_number"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    template_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("approval_templates.id", ondelete="CASCADE")
    )
    step_no: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(100))
    decision_rule: Mapped[str] = mapped_column(String(10))

    template: Mapped[ApprovalTemplate] = relationship(back_populates="steps")
    approvers: Mapped[list["ApprovalStepApprover"]] = relationship(
        cascade="all, delete-orphan", lazy="selectin"
    )


class ApprovalStepApprover(Base):
    __tablename__ = "approval_step_approvers"

    step_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("approval_steps.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"), primary_key=True)

    user: Mapped["User"] = relationship("User", lazy="joined")


class ApprovalInstance(Base):
    __tablename__ = "approval_instances"
    __table_args__ = (
        CheckConstraint("entity_type IN ('TIMESHEET', 'INVOICE')", name="ck_instance_entity_type"),
        CheckConstraint(
            "status IN ('IN_PROGRESS', 'APPROVED', 'RETURNED', 'REJECTED', 'WITHDRAWN')",
            name="ck_instance_status",
        ),
        UniqueConstraint("entity_type", "entity_id", "round_no", name="uq_instance_round"),
        Index(
            "uq_one_open_instance",
            "entity_type",
            "entity_id",
            unique=True,
            postgresql_where=text("status = 'IN_PROGRESS'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    entity_type: Mapped[str] = mapped_column(String(20))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    template_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("approval_templates.id")
    )
    round_no: Mapped[int] = mapped_column(Integer)
    current_step_no: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, server_default="1")


class ApprovalTask(Base):
    """One row per approver per step, created when a round starts (a snapshot of the chain)."""

    __tablename__ = "approval_tasks"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('PENDING', 'APPROVED', 'RETURNED', 'REJECTED', 'SKIPPED', 'CANCELLED')",
            name="ck_task_decision",
        ),
        CheckConstraint("decision_rule IN ('ANY', 'ALL')", name="ck_task_rule"),
        UniqueConstraint("instance_id", "step_no", "approver_id", name="uq_task_per_step"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    instance_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("approval_instances.id", ondelete="CASCADE")
    )
    step_no: Mapped[int] = mapped_column(Integer)
    step_name: Mapped[str] = mapped_column(String(100))
    decision_rule: Mapped[str] = mapped_column(String(10))
    approver_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id"))
    decision: Mapped[str] = mapped_column(String(20), server_default="PENDING")
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
