"""Projects and project assignments. Admins only."""

import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cbs_portal.models.identity import Role, User
from cbs_portal.models.projects import Project, ProjectAssignment
from cbs_portal.security.errors import NotFound
from cbs_portal.services import audit

PROJECT_STATUSES = ("PLANNED", "ACTIVE", "ON_HOLD", "CLOSED")


def _project_summary(project: Project) -> dict:
    return {"code": project.code, "name": project.name, "status": project.status,
            "billable": project.billable}


def list_projects(db: Session) -> list[Project]:
    return list(db.scalars(select(Project).order_by(Project.code)).all())


def get_project(db: Session, project_id: uuid.UUID) -> Project:
    project = db.get(Project, project_id)
    if project is None:
        raise NotFound()
    return project


def save_project(
    db: Session,
    *,
    actor: User,
    project: Project | None,
    code: str,
    name: str,
    vendor_id: uuid.UUID | None,
    billable: bool,
    status: str,
    start_date: date | None,
    end_date: date | None,
) -> Project:
    code = code.strip().upper()
    name = name.strip()
    if not code or not name:
        raise ValueError("Code and name are required")
    if status not in PROJECT_STATUSES:
        raise ValueError("Choose a valid status")
    if start_date and end_date and end_date < start_date:
        raise ValueError("End date cannot be before start date")
    duplicate = db.scalar(select(Project.id).where(Project.code == code))
    if duplicate is not None and (project is None or duplicate != project.id):
        raise ValueError(f"Project code {code} is already in use")

    if project is None:
        project = Project(code=code, name=name, vendor_id=vendor_id, billable=billable,
                          status=status, start_date=start_date, end_date=end_date)
        db.add(project)
        db.flush()
        audit.record(db, actor=actor, action="PROJECT_CREATED", entity_type="PROJECT",
                     entity_id=project.id, after=_project_summary(project))
        return project

    before = _project_summary(project)
    project.code, project.name, project.vendor_id = code, name, vendor_id
    project.billable, project.status = billable, status
    project.start_date, project.end_date = start_date, end_date
    db.flush()
    audit.record(db, actor=actor, action="PROJECT_UPDATED", entity_type="PROJECT",
                 entity_id=project.id, before=before, after=_project_summary(project))
    return project


def list_assignments_for_project(db: Session, project_id: uuid.UUID) -> list[ProjectAssignment]:
    return list(
        db.scalars(
            select(ProjectAssignment)
            .where(ProjectAssignment.project_id == project_id)
            .order_by(ProjectAssignment.start_date.desc())
        ).all()
    )


def list_assignments_for_user(db: Session, user_id: uuid.UUID) -> list[ProjectAssignment]:
    return list(
        db.scalars(
            select(ProjectAssignment)
            .where(ProjectAssignment.user_id == user_id)
            .order_by(ProjectAssignment.start_date.desc())
        ).all()
    )


def add_assignment(
    db: Session,
    *,
    actor: User,
    project: Project,
    user_id: uuid.UUID,
    hourly_rate: Decimal | None,
    currency: str,
    start_date: date,
    end_date: date | None,
) -> ProjectAssignment:
    contractor = db.get(User, user_id)
    if contractor is None or Role.CONTRACTOR.value not in contractor.role_names:
        raise ValueError("Choose a contractor")
    if project.status == "CLOSED":
        raise ValueError("Cannot assign people to a closed project")
    if end_date and end_date < start_date:
        raise ValueError("End date cannot be before start date")
    if hourly_rate is not None and hourly_rate < 0:
        raise ValueError("Hourly rate cannot be negative")
    currency = currency.strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("Currency must be a 3-letter code, e.g. USD")

    assignment = ProjectAssignment(
        project_id=project.id,
        user_id=user_id,
        hourly_rate=hourly_rate,
        currency=currency,
        start_date=start_date,
        end_date=end_date,
        is_active=True,
    )
    try:
        with db.begin_nested():
            db.add(assignment)
            db.flush()
    except IntegrityError as exc:
        raise ValueError(
            "This contractor already has an overlapping active assignment on this project"
        ) from exc
    audit.record(
        db,
        actor=actor,
        action="ASSIGNMENT_CREATED",
        entity_type="ASSIGNMENT",
        entity_id=assignment.id,
        after={"project": project.code, "contractor_id": str(user_id),
               "rate": str(hourly_rate) if hourly_rate is not None else None,
               "currency": currency, "start": start_date.isoformat(),
               "end": end_date.isoformat() if end_date else None},
    )
    return assignment


def end_assignment(
    db: Session, *, actor: User, assignment_id: uuid.UUID, end_date: date
) -> ProjectAssignment:
    assignment = db.get(ProjectAssignment, assignment_id)
    if assignment is None:
        raise NotFound()
    if not assignment.is_active:
        raise ValueError("This assignment has already ended")
    if end_date < assignment.start_date:
        raise ValueError("End date cannot be before the assignment start date")
    before = {"end": assignment.end_date.isoformat() if assignment.end_date else None}
    assignment.end_date = end_date
    assignment.is_active = False
    db.flush()
    audit.record(db, actor=actor, action="ASSIGNMENT_ENDED", entity_type="ASSIGNMENT",
                 entity_id=assignment.id, before=before,
                 after={"end": end_date.isoformat()})
    return assignment
