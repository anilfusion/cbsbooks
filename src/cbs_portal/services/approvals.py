"""The approval engine. Generic over entity types (timesheets now, invoices later).

Rules implemented here:
- A submitted item gets its own approval round, copied from the chain at that moment.
- Steps run in order. Only the current step's tasks can be decided.
- ANY: one approval completes the step; the other tasks in that step are SKIPPED.
- ALL: every approver in the step must approve before the step completes.
- RETURNED or REJECTED by any approver closes the round; a comment is required.
- The owner of an item can never approve it, at any step.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cbs_portal.models.approvals import (
    ApprovalInstance,
    ApprovalStep,
    ApprovalStepApprover,
    ApprovalTask,
    ApprovalTemplate,
)
from cbs_portal.models.identity import Role, User
from cbs_portal.models.invoices import InvoiceLine
from cbs_portal.models.projects import Project
from cbs_portal.models.timesheets import TimesheetEntry
from cbs_portal.security.errors import Forbidden, NotFound
from cbs_portal.services import audit

ENTITY_TYPES = ("TIMESHEET", "INVOICE")
RULES = ("ANY", "ALL")
DECISIONS = ("APPROVED", "RETURNED", "REJECTED")


@dataclass(frozen=True)
class DecisionOutcome:
    entity_type: str
    entity_id: uuid.UUID
    result: str  # PENDING, ADVANCED, APPROVED, RETURNED, REJECTED


# ---- chains (templates) ----------------------------------------------------

def chain_projects(db: Session, *, entity_type: str, entity_id: uuid.UUID) -> list[uuid.UUID]:
    """The projects a timesheet or invoice has hours on, most hours first (ties: project code)."""
    if entity_type == "TIMESHEET":
        pairs = db.execute(
            select(TimesheetEntry.project_id, func.sum(TimesheetEntry.hours))
            .where(TimesheetEntry.timesheet_id == entity_id)
            .group_by(TimesheetEntry.project_id)).all()
    elif entity_type == "INVOICE":
        pairs = db.execute(
            select(InvoiceLine.project_id, func.sum(InvoiceLine.quantity))
            .where(InvoiceLine.invoice_id == entity_id, InvoiceLine.line_type == "TIMESHEET",
                   InvoiceLine.project_id.is_not(None))
            .group_by(InvoiceLine.project_id)).all()
    else:
        return []
    totals = {project_id: Decimal(total or 0) for project_id, total in pairs}
    codes = {p.id: p.code for p in db.scalars(select(Project).where(Project.id.in_(totals))).all()} \
        if totals else {}
    return sorted(totals, key=lambda pid: (-totals[pid], codes.get(pid, "")))


def select_template(
    db: Session, *, entity_type: str, owner_id: uuid.UUID,
    project_ids: Sequence[uuid.UUID] = (),
) -> ApprovalTemplate:
    """Most specific active chain wins: contractor + project > contractor > project > default.

    project_ids are the record's projects, most hours first. A project chain applies when its
    project is one of them; if several apply, the one listed first (most hours) wins.
    """
    candidates = db.scalars(
        select(ApprovalTemplate).where(
            ApprovalTemplate.entity_type == entity_type,
            ApprovalTemplate.is_active.is_(True),
        )
    ).all()
    rank = {pid: i for i, pid in enumerate(project_ids)}
    best: ApprovalTemplate | None = None
    best_key: tuple[int, int] = (-1, 0)
    for template in candidates:
        if template.contractor_user_id not in (None, owner_id):
            continue
        if template.project_id is not None and template.project_id not in rank:
            continue
        score = (2 if template.contractor_user_id else 0) + (1 if template.project_id else 0)
        key = (score, -rank.get(template.project_id, 0))
        if best is None or key > best_key:
            best, best_key = template, key
    if best is None:
        raise ValueError("No approval chain is set up for this. Ask an admin to create one.")
    return best


def create_template(
    db: Session,
    *,
    actor: User,
    name: str,
    entity_type: str,
    is_default: bool,
    contractor_user_id: uuid.UUID | None,
    project_id: uuid.UUID | None,
) -> ApprovalTemplate:
    name = name.strip()
    if not name:
        raise ValueError("Give the chain a name")
    if entity_type not in ENTITY_TYPES:
        raise ValueError("Choose an entity type")
    if is_default and (contractor_user_id or project_id):
        raise ValueError("A default chain cannot be limited to a contractor or project")
    if is_default and db.scalar(
        select(ApprovalTemplate.id).where(
            ApprovalTemplate.entity_type == entity_type, ApprovalTemplate.is_default.is_(True)
        )
    ):
        raise ValueError(f"A default chain for {entity_type.lower()}s already exists")
    template = ApprovalTemplate(
        name=name,
        entity_type=entity_type,
        is_default=is_default,
        contractor_user_id=contractor_user_id,
        project_id=project_id,
        is_active=True,
    )
    db.add(template)
    db.flush()
    audit.record(db, actor=actor, action="APPROVAL_TEMPLATE_CREATED",
                 entity_type="APPROVAL_TEMPLATE", entity_id=template.id,
                 after={"name": name, "entity_type": entity_type, "is_default": is_default})
    return template


def approver_candidates(db: Session) -> list[User]:
    return list(
        db.scalars(
            select(User)
            .where(User.is_active.is_(True))
            .where(User.roles.any(role=Role.APPROVER.value))
            .order_by(User.full_name)
        ).all()
    )


def add_step(
    db: Session,
    *,
    actor: User,
    template: ApprovalTemplate,
    name: str,
    rule: str,
    approver_ids: list[uuid.UUID],
) -> ApprovalStep:
    name = name.strip()
    if not name:
        raise ValueError("Give the step a name")
    if rule not in RULES:
        raise ValueError("Choose ANY or ALL for this step")
    if not approver_ids:
        raise ValueError("Choose at least one approver for this step")
    users = [db.get(User, uid) for uid in set(approver_ids)]
    for approver in users:
        if approver is None or not approver.is_active:
            raise ValueError("Every approver must be an active user")
        if Role.APPROVER.value not in approver.role_names:
            raise ValueError(f"{approver.full_name} does not have the Approver role")

    next_no = (max((s.step_no for s in template.steps), default=0)) + 1
    step = ApprovalStep(template_id=template.id, step_no=next_no, name=name, decision_rule=rule)
    db.add(step)
    db.flush()
    for approver in users:
        db.add(ApprovalStepApprover(step_id=step.id, user_id=approver.id))
    db.flush()
    db.refresh(template)
    audit.record(db, actor=actor, action="APPROVAL_STEP_ADDED", entity_type="APPROVAL_TEMPLATE",
                 entity_id=template.id,
                 after={"step": next_no, "name": name, "rule": rule,
                        "approvers": sorted(str(u.id) for u in users)})
    return step


def remove_step(db: Session, *, actor: User, step: ApprovalStep) -> None:
    template_id = step.template_id
    audit.record(db, actor=actor, action="APPROVAL_STEP_REMOVED", entity_type="APPROVAL_TEMPLATE",
                 entity_id=template_id, before={"step": step.step_no, "name": step.name})
    db.delete(step)
    db.flush()


def delete_template(db: Session, *, actor: User, template: ApprovalTemplate) -> None:
    """Delete a chain that no approval round has used. Used chains stay, so past rounds keep their history."""
    used = db.scalar(select(func.count()).select_from(ApprovalInstance).where(
        ApprovalInstance.template_id == template.id)) or 0
    if used:
        raise ValueError(f"This chain was used by {used} approval round(s), so it cannot be deleted. "
                         "Create a new chain for future work instead.")
    audit.record(db, actor=actor, action="APPROVAL_TEMPLATE_DELETED", entity_type="APPROVAL_TEMPLATE",
                 entity_id=template.id, before={"name": template.name,
                                                "entity_type": template.entity_type})
    db.delete(template)
    db.flush()


def chain_name(db: Session, instance: ApprovalInstance | None) -> str | None:
    """Name of the chain a round was started from, for display."""
    if instance is None or instance.template_id is None:
        return None
    template = db.get(ApprovalTemplate, instance.template_id)
    return template.name if template else None


# ---- rounds ----------------------------------------------------------------

def open_round_for(db: Session, entity_type: str, entity_id: uuid.UUID) -> ApprovalInstance | None:
    return db.scalar(
        select(ApprovalInstance).where(
            ApprovalInstance.entity_type == entity_type,
            ApprovalInstance.entity_id == entity_id,
            ApprovalInstance.status == "IN_PROGRESS",
        )
    )


def start_round(
    db: Session, *, entity_type: str, entity_id: uuid.UUID, owner: User, template: ApprovalTemplate
) -> ApprovalInstance:
    if open_round_for(db, entity_type, entity_id) is not None:
        raise ValueError("This is already awaiting approval")
    if not template.steps:
        raise ValueError("The approval chain has no steps. Ask an admin to add them.")

    last_round = db.scalar(
        select(func.max(ApprovalInstance.round_no)).where(
            ApprovalInstance.entity_type == entity_type,
            ApprovalInstance.entity_id == entity_id,
        )
    ) or 0
    instance = ApprovalInstance(
        entity_type=entity_type,
        entity_id=entity_id,
        owner_id=owner.id,
        template_id=template.id,
        round_no=last_round + 1,
        current_step_no=template.steps[0].step_no,
        status="IN_PROGRESS",
        started_at=datetime.now(UTC),
    )
    db.add(instance)
    db.flush()

    for step in template.steps:
        pool = [a.user_id for a in step.approvers
                if a.user_id != owner.id and a.user.is_active]
        if not pool:
            raise ValueError(
                f"Step '{step.name}' has no active approver other than you. "
                "Ask an admin to change the chain."
            )
        for approver_id in pool:
            db.add(ApprovalTask(
                instance_id=instance.id,
                step_no=step.step_no,
                step_name=step.name,
                decision_rule=step.decision_rule,
                approver_id=approver_id,
                decision="PENDING",
            ))
    db.flush()
    return instance


def _close_open_tasks(db: Session, instance: ApprovalInstance, decision: str) -> None:
    for task in db.scalars(
        select(ApprovalTask).where(
            ApprovalTask.instance_id == instance.id, ApprovalTask.decision == "PENDING"
        )
    ).all():
        task.decision = decision


def withdraw_round(
    db: Session, *, actor: User, instance: ApprovalInstance, reason: str | None = None
) -> None:
    if instance.status != "IN_PROGRESS":
        raise ValueError("This approval is already finished")
    _close_open_tasks(db, instance, "CANCELLED")
    instance.status = "WITHDRAWN"
    instance.current_step_no = None
    instance.completed_at = datetime.now(UTC)
    instance.version += 1
    db.flush()
    audit.record(db, actor=actor, action="APPROVAL_WITHDRAWN", entity_type=instance.entity_type,
                 entity_id=instance.entity_id, reason=reason,
                 after={"round": instance.round_no})


def reset_current_step(db: Session, *, actor: User, instance: ApprovalInstance) -> None:
    """Restart the active step after the item was edited during review: every approver on it
    must decide again (D4). Earlier steps are already complete and are not touched."""
    if instance.status != "IN_PROGRESS" or instance.current_step_no is None:
        raise ValueError("This approval is no longer open")
    tasks = db.scalars(
        select(ApprovalTask).where(
            ApprovalTask.instance_id == instance.id,
            ApprovalTask.step_no == instance.current_step_no,
        )
    ).all()
    for task in tasks:
        task.decision = "PENDING"
        task.comment = None
        task.decided_at = None
    instance.version += 1
    db.flush()
    audit.record(db, actor=actor, action="APPROVAL_STEP_RESTARTED",
                 entity_type=instance.entity_type, entity_id=instance.entity_id,
                 after={"step": instance.current_step_no})


def decide(
    db: Session,
    *,
    task_id: uuid.UUID,
    actor: User,
    decision: str,
    comment: str | None,
) -> DecisionOutcome:
    task = db.get(ApprovalTask, task_id)
    if task is None:
        raise NotFound()
    instance = db.scalar(
        select(ApprovalInstance).where(ApprovalInstance.id == task.instance_id).with_for_update()
    )
    if task.approver_id != actor.id:
        raise Forbidden()
    if actor.id == instance.owner_id:
        raise Forbidden()
    if decision not in DECISIONS:
        raise ValueError("Choose Approve, Return or Reject")
    if instance.status != "IN_PROGRESS" or task.decision != "PENDING":
        raise ValueError("This approval is no longer open")
    if task.step_no != instance.current_step_no:
        raise ValueError("Earlier steps must be approved before this one")
    comment = (comment or "").strip()
    if decision != "APPROVED" and not comment:
        raise ValueError("Add a comment explaining why you are returning or rejecting this")

    now = datetime.now(UTC)
    task.decided_at = now
    task.comment = comment or None
    entity = (instance.entity_type, instance.entity_id)

    if decision != "APPROVED":
        task.decision = decision
        _close_open_tasks(db, instance, "CANCELLED")
        instance.status = decision
        instance.current_step_no = None
        instance.completed_at = now
        instance.version += 1
        db.flush()
        audit.record(db, actor=actor, action="APPROVAL_DECIDED", entity_type=instance.entity_type,
                     entity_id=instance.entity_id, reason=comment,
                     after={"decision": decision, "step": task.step_no})
        return DecisionOutcome(*entity, decision)

    task.decision = "APPROVED"
    step_tasks = db.scalars(
        select(ApprovalTask).where(
            ApprovalTask.instance_id == instance.id, ApprovalTask.step_no == task.step_no
        )
    ).all()
    if task.decision_rule == "ANY":
        for other in step_tasks:
            if other.id != task.id and other.decision == "PENDING":
                other.decision = "SKIPPED"
        step_done = True
    else:
        step_done = all(t.decision == "APPROVED" for t in step_tasks)

    result = "PENDING"
    if step_done:
        next_step = db.scalar(
            select(func.min(ApprovalTask.step_no)).where(
                ApprovalTask.instance_id == instance.id,
                ApprovalTask.step_no > task.step_no,
            )
        )
        if next_step is None:
            instance.status = "APPROVED"
            instance.current_step_no = None
            instance.completed_at = now
            result = "APPROVED"
        else:
            instance.current_step_no = next_step
            result = "ADVANCED"
        instance.version += 1
    db.flush()
    audit.record(db, actor=actor, action="APPROVAL_DECIDED", entity_type=instance.entity_type,
                 entity_id=instance.entity_id, reason=comment or None,
                 after={"decision": "APPROVED", "step": task.step_no, "result": result})
    return DecisionOutcome(*entity, result)


def open_tasks_for(db: Session, approver: User) -> list[ApprovalTask]:
    return list(
        db.scalars(
            select(ApprovalTask)
            .join(ApprovalInstance, ApprovalInstance.id == ApprovalTask.instance_id)
            .where(
                ApprovalTask.approver_id == approver.id,
                ApprovalTask.decision == "PENDING",
                ApprovalInstance.status == "IN_PROGRESS",
                ApprovalInstance.current_step_no == ApprovalTask.step_no,
            )
            .order_by(ApprovalTask.created_at)
        ).all()
    )


def chain_view(db: Session, instance: ApprovalInstance | None) -> list[dict]:
    """A display-ready view of one round: each step with its status and each approver's decision."""
    if instance is None:
        return []
    tasks = db.scalars(
        select(ApprovalTask)
        .where(ApprovalTask.instance_id == instance.id)
        .order_by(ApprovalTask.step_no, ApprovalTask.created_at)
    ).all()
    steps: dict[int, dict] = {}
    for task in tasks:
        step = steps.setdefault(task.step_no, {
            "step_no": task.step_no, "name": task.step_name, "rule": task.decision_rule,
            "tasks": [],
        })
        step["tasks"].append({
            "approver": db.get(User, task.approver_id).full_name,
            "decision": task.decision,
            "comment": task.comment,
            "decided_at": task.decided_at,
        })
    view = []
    for step_no in sorted(steps):
        step = steps[step_no]
        decisions = {t["decision"] for t in step["tasks"]}
        if decisions & {"RETURNED", "REJECTED"}:
            status = "RETURNED" if "RETURNED" in decisions else "REJECTED"
        elif step_no == instance.current_step_no and instance.status == "IN_PROGRESS":
            status = "ACTIVE"
        elif decisions <= {"APPROVED", "SKIPPED"} and "APPROVED" in decisions:
            status = "DONE"
        elif decisions == {"CANCELLED"} or instance.status == "WITHDRAWN":
            status = "CANCELLED"
        else:
            status = "WAITING"
        step["status"] = status
        view.append(step)
    return view
