"""Weekly timesheets: entries, submission, withdrawal, decisions from the approval engine, and
admin corrections. Approved hours are the only hours invoicing may use (Phase 4)."""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cbs_portal.models.approvals import ApprovalInstance
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import InvoiceLine
from cbs_portal.models.projects import Project, ProjectAssignment
from cbs_portal.models.timesheets import Timesheet, TimesheetEntry
from cbs_portal.security.errors import Forbidden, NotFound
from cbs_portal.security.permissions import PROFILE_VIEWERS
from cbs_portal.services import approvals, audit, workflow

ENTITY = "TIMESHEET"
STATUSES = ("DRAFT", "SUBMITTED", "APPROVED", "REJECTED")
PROFILE_VIEWERS_VALUES = frozenset(r.value for r in PROFILE_VIEWERS)
EDITABLE_STATUSES = ("DRAFT", "REJECTED")
MAX_HOURS_PER_DAY = Decimal(24)


def week_start_for(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _roles(user: User) -> set[str]:
    return set(user.role_names)


def get_timesheet_for_week(db: Session, user_id: uuid.UUID, week: date) -> Timesheet | None:
    return db.scalar(
        select(Timesheet).where(Timesheet.user_id == user_id, Timesheet.week_start == week)
    )


def get_or_create_timesheet(db: Session, owner: User, week: date) -> Timesheet:
    timesheet = get_timesheet_for_week(db, owner.id, week)
    if timesheet is None:
        timesheet = Timesheet(user_id=owner.id, week_start=week, status="DRAFT",
                              total_hours=Decimal(0))
        db.add(timesheet)
        db.flush()
        workflow.record_transition(db, entity_type=ENTITY, entity_id=timesheet.id,
                                   from_status=None, to_status="DRAFT", actor=owner)
    return timesheet


def list_own_timesheets(db: Session, owner: User) -> list[Timesheet]:
    return list(db.scalars(
        select(Timesheet).where(Timesheet.user_id == owner.id)
        .order_by(Timesheet.week_start.desc())
    ).all())


def list_own_timesheets_for_user(db: Session, user_id: uuid.UUID) -> list[Timesheet]:
    return list(db.scalars(
        select(Timesheet).where(Timesheet.user_id == user_id)
        .order_by(Timesheet.week_start.desc()).limit(12)
    ).all())


def list_timesheets(db: Session, viewer: User, status: str | None = None) -> list[Timesheet]:
    if not _roles(viewer) & PROFILE_VIEWERS_VALUES:
        raise Forbidden()
    stmt = select(Timesheet).order_by(Timesheet.week_start.desc(), Timesheet.created_at)
    if status:
        stmt = stmt.where(Timesheet.status == status)
    return list(db.scalars(stmt).all())


def get_timesheet_for_viewer(db: Session, viewer: User, timesheet_id: uuid.UUID) -> Timesheet:
    timesheet = db.get(Timesheet, timesheet_id)
    if timesheet is None:
        raise NotFound()
    is_owner = viewer.id == timesheet.user_id
    if not is_owner and not _roles(viewer) & PROFILE_VIEWERS_VALUES:
        raise Forbidden()
    if not is_owner:
        audit.record(db, actor=viewer, action="TIMESHEET_VIEWED", entity_type=ENTITY,
                     entity_id=timesheet.id)
    return timesheet


def _assert_editable(actor: User, timesheet: Timesheet) -> None:
    is_owner = actor.id == timesheet.user_id and Role.CONTRACTOR.value in _roles(actor)
    is_admin = Role.ADMIN.value in _roles(actor)
    if not (is_owner or is_admin):
        raise Forbidden()
    if timesheet.status not in EDITABLE_STATUSES:
        raise ValueError(
            "This timesheet is locked while it is awaiting approval or after approval. "
            "Withdraw it first, or ask an admin to reopen it."
        )


def _recalculate_total(timesheet: Timesheet) -> None:
    timesheet.total_hours = sum((e.hours for e in timesheet.entries), Decimal(0))
    timesheet.version += 1


def _checked_fields(
    db: Session,
    *,
    owner_id: uuid.UUID,
    timesheet: Timesheet,
    work_date: date,
    project_id: uuid.UUID,
    hours: str,
    task: str,
    description: str | None,
    billable: bool,
    entry_id: uuid.UUID | None = None,
) -> tuple[Project, dict]:
    """The rules for one hours line. entry_id is the line being corrected, if any (it is not
    counted twice against the day's total)."""
    if not timesheet.week_start <= work_date <= timesheet.week_start + timedelta(days=6):
        raise ValueError("That date is outside this week")
    try:
        hours_value = Decimal(hours)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Hours must be a number, for example 7.5") from exc
    if not Decimal(0) < hours_value <= MAX_HOURS_PER_DAY:
        raise ValueError("Hours must be more than 0 and no more than 24")
    task_text = (task or "").strip()
    if not task_text:
        raise ValueError("Enter the task you worked on")
    if len(task_text) > 200:
        raise ValueError("The task must be 200 characters or fewer")

    project = db.get(Project, project_id)
    if project is None or project.status != "ACTIVE":
        raise ValueError("Choose an active project")
    assigned = db.scalar(
        select(ProjectAssignment.id).where(
            ProjectAssignment.project_id == project.id,
            ProjectAssignment.user_id == owner_id,
            ProjectAssignment.is_active.is_(True),
            ProjectAssignment.start_date <= work_date,
            (ProjectAssignment.end_date.is_(None)) | (ProjectAssignment.end_date >= work_date),
        )
    )
    if assigned is None:
        raise ValueError("You are not assigned to this project on that date")

    booked_query = (select(func.coalesce(func.sum(TimesheetEntry.hours), 0))
                    .join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
                    .where(Timesheet.user_id == owner_id, TimesheetEntry.work_date == work_date))
    if entry_id is not None:
        booked_query = booked_query.where(TimesheetEntry.id != entry_id)
    if Decimal(db.scalar(booked_query)) + hours_value > MAX_HOURS_PER_DAY:
        raise ValueError("That would be more than 24 hours on this day")
    return project, {
        "work_date": work_date,
        "hours": hours_value,
        "billable": bool(billable and project.billable),
        "task": task_text,
        "description": (description or "").strip() or None,
    }


def add_entry(
    db: Session,
    *,
    actor: User,
    timesheet: Timesheet,
    work_date: date,
    project_id: uuid.UUID,
    hours: str,
    task: str,
    description: str | None,
    billable: bool,
) -> TimesheetEntry:
    _assert_editable(actor, timesheet)
    project, fields = _checked_fields(
        db, owner_id=timesheet.user_id, timesheet=timesheet, work_date=work_date,
        project_id=project_id, hours=hours, task=task, description=description, billable=billable)
    entry = TimesheetEntry(timesheet_id=timesheet.id, project_id=project.id, **fields)
    db.add(entry)
    timesheet.entries.append(entry)
    db.flush()
    _recalculate_total(timesheet)
    if actor.id != timesheet.user_id:
        audit.record(db, actor=actor, action="ENTRY_ADDED_BY_ADMIN", entity_type=ENTITY,
                     entity_id=timesheet.id,
                     after={"project": project.code, "date": work_date.isoformat(),
                            "hours": str(fields["hours"])})
    return entry


def update_entry(
    db: Session,
    *,
    actor: User,
    entry: TimesheetEntry,
    work_date: date,
    project_id: uuid.UUID,
    hours: str,
    task: str,
    description: str | None,
    billable: bool,
) -> TimesheetEntry:
    timesheet = entry.timesheet
    _assert_editable(actor, timesheet)
    if billed_on_invoice(db, timesheet.id):
        raise ValueError("These hours are on an invoice. Remove them from the invoice first.")
    project, fields = _checked_fields(
        db, owner_id=timesheet.user_id, timesheet=timesheet, work_date=work_date,
        project_id=project_id, hours=hours, task=task, description=description, billable=billable,
        entry_id=entry.id)
    before = {"project": entry.project.code, "date": entry.work_date.isoformat(),
              "hours": str(entry.hours), "task": entry.task}
    entry.project_id = project.id
    for name, value in fields.items():
        setattr(entry, name, value)
    db.flush()
    _recalculate_total(timesheet)
    audit.record(db, actor=actor, action="ENTRY_UPDATED", entity_type=ENTITY,
                 entity_id=timesheet.id, before=before,
                 after={"project": project.code, "date": work_date.isoformat(),
                        "hours": str(fields["hours"]), "task": fields["task"]})
    return entry


def billed_on_invoice(db: Session, timesheet_id: uuid.UUID) -> bool:
    """True when any hour on this timesheet sits on an invoice line (a live invoice)."""
    return bool(db.scalar(
        select(func.count()).select_from(InvoiceLine)
        .join(TimesheetEntry, TimesheetEntry.id == InvoiceLine.timesheet_entry_id)
        .where(TimesheetEntry.timesheet_id == timesheet_id)
    ))


def delete_entry(db: Session, *, actor: User, entry: TimesheetEntry) -> None:
    timesheet = entry.timesheet
    _assert_editable(actor, timesheet)
    if billed_on_invoice(db, timesheet.id):
        raise ValueError("These hours are on an invoice. Remove them from the invoice first.")
    if actor.id != timesheet.user_id:
        audit.record(db, actor=actor, action="ENTRY_DELETED_BY_ADMIN", entity_type=ENTITY,
                     entity_id=timesheet.id,
                     before={"project": entry.project.code,
                             "date": entry.work_date.isoformat(), "hours": str(entry.hours)})
    timesheet.entries.remove(entry)
    db.flush()
    _recalculate_total(timesheet)


def submit(db: Session, *, actor: User, timesheet: Timesheet) -> None:
    if actor.id != timesheet.user_id:
        raise Forbidden()
    if timesheet.status not in EDITABLE_STATUSES:
        raise ValueError("Only a draft or returned timesheet can be submitted")
    if not timesheet.entries:
        raise ValueError("Add at least one entry before submitting")

    template = approvals.select_template(db, entity_type=ENTITY, owner_id=timesheet.user_id,
                                         project_ids=approvals.chain_projects(db, entity_type=ENTITY, entity_id=timesheet.id))
    instance = approvals.start_round(db, entity_type=ENTITY, entity_id=timesheet.id,
                                     owner=timesheet.owner, template=template)
    previous = timesheet.status
    timesheet.status = "SUBMITTED"
    timesheet.submitted_at = datetime.now(UTC)
    timesheet.current_instance_id = instance.id
    timesheet.decision_comment = None
    timesheet.version += 1
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=timesheet.id,
                               from_status=previous, to_status="SUBMITTED", actor=actor)


def withdraw(db: Session, *, actor: User, timesheet: Timesheet) -> None:
    if actor.id != timesheet.user_id:
        raise Forbidden()
    instance = approvals.open_round_for(db, ENTITY, timesheet.id)
    if timesheet.status != "SUBMITTED" or instance is None:
        raise ValueError("Only a submitted timesheet can be withdrawn")
    approvals.withdraw_round(db, actor=actor, instance=instance, reason="Withdrawn by contractor")
    timesheet.status = "DRAFT"
    timesheet.version += 1
    db.flush()
    workflow.record_transition(db, entity_type=ENTITY, entity_id=timesheet.id,
                               from_status="SUBMITTED", to_status="DRAFT", actor=actor,
                               comment="Withdrawn")


def decide_task(
    db: Session, *, actor: User, task_id: uuid.UUID, decision: str, comment: str | None
) -> approvals.DecisionOutcome:
    outcome = approvals.decide(db, task_id=task_id, actor=actor, decision=decision,
                               comment=comment)
    timesheet = db.get(Timesheet, outcome.entity_id)
    if outcome.result == "APPROVED":
        timesheet.status = "APPROVED"
        timesheet.approved_at = datetime.now(UTC)
        timesheet.decided_at = timesheet.approved_at
        timesheet.decision_comment = None
        workflow.record_transition(db, entity_type=ENTITY, entity_id=timesheet.id,
                                   from_status="SUBMITTED", to_status="APPROVED", actor=actor)
    elif outcome.result in ("RETURNED", "REJECTED"):
        timesheet.status = "REJECTED"
        timesheet.decided_at = datetime.now(UTC)
        timesheet.decision_comment = (comment or "").strip()
        workflow.record_transition(db, entity_type=ENTITY, entity_id=timesheet.id,
                                   from_status="SUBMITTED", to_status="REJECTED", actor=actor,
                                   comment=f"{outcome.result.title()}: {(comment or '').strip()}")
    timesheet.version += 1
    db.flush()
    return outcome


def admin_reopen(db: Session, *, actor: User, timesheet: Timesheet, reason: str) -> None:
    if Role.ADMIN.value not in _roles(actor):
        raise Forbidden()
    reason = reason.strip()
    if len(reason) < 5:
        raise ValueError("Give a reason for reopening this timesheet")
    previous = timesheet.status
    if previous == "SUBMITTED":
        instance = approvals.open_round_for(db, ENTITY, timesheet.id)
        if instance is not None:
            approvals.withdraw_round(db, actor=actor, instance=instance, reason=reason)
    elif previous == "APPROVED":
        if billed_on_invoice(db, timesheet.id):
            raise ValueError("Hours from this timesheet are on an invoice. Remove them from the invoice before reopening.")
        timesheet.approved_at = None
    else:
        raise ValueError("Only submitted or approved timesheets can be reopened")
    timesheet.status = "DRAFT"
    timesheet.version += 1
    db.flush()
    audit.record(db, actor=actor, action="TIMESHEET_REOPENED", entity_type=ENTITY,
                 entity_id=timesheet.id, reason=reason, before={"status": previous},
                 after={"status": "DRAFT"})
    workflow.record_transition(db, entity_type=ENTITY, entity_id=timesheet.id,
                               from_status=previous, to_status="DRAFT", actor=actor,
                               comment=f"Reopened by admin: {reason}")


def approved_entries(
    db: Session, *, user_id: uuid.UUID, start: date, end: date
) -> list[TimesheetEntry]:
    """Hours that may be put on an invoice: entries on APPROVED timesheets within the period.
    Phase 4 will further exclude entries already on an invoice line."""
    return list(db.scalars(
        select(TimesheetEntry)
        .join(Timesheet, Timesheet.id == TimesheetEntry.timesheet_id)
        .where(
            Timesheet.user_id == user_id,
            Timesheet.status == "APPROVED",
            TimesheetEntry.work_date >= start,
            TimesheetEntry.work_date <= end,
        )
        .order_by(TimesheetEntry.work_date)
    ).all())


def current_round(db: Session, timesheet: Timesheet) -> ApprovalInstance | None:
    """The most recent approval round for this timesheet, open or finished."""
    if timesheet.current_instance_id is None:
        return None
    return db.get(ApprovalInstance, timesheet.current_instance_id)


def assigned_projects_for_week(db: Session, user_id: uuid.UUID, monday: date) -> list[Project]:
    """Active projects the contractor may book hours on during this week."""
    sunday = monday + timedelta(days=6)
    return list(db.scalars(
        select(Project)
        .join(ProjectAssignment, ProjectAssignment.project_id == Project.id)
        .where(
            ProjectAssignment.user_id == user_id,
            ProjectAssignment.is_active.is_(True),
            ProjectAssignment.start_date <= sunday,
            (ProjectAssignment.end_date.is_(None)) | (ProjectAssignment.end_date >= monday),
            Project.status == "ACTIVE",
        )
        .distinct()
        .order_by(Project.code)
    ).all())
