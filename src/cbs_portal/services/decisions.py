"""Routes an approver's decision to the service that owns the item (timesheet or invoice)."""

import uuid

from sqlalchemy.orm import Session

from cbs_portal.models.approvals import ApprovalInstance, ApprovalTask
from cbs_portal.models.identity import User
from cbs_portal.security.errors import NotFound
from cbs_portal.services import approvals, invoices, timesheets


def decide(db: Session, *, actor: User, task_id: uuid.UUID, decision: str,
           comment: str | None) -> approvals.DecisionOutcome:
    task = db.get(ApprovalTask, task_id)
    if task is None:
        raise NotFound()
    instance = db.get(ApprovalInstance, task.instance_id)
    if instance.entity_type == "INVOICE":
        return invoices.decide_task(db, actor=actor, task_id=task_id, decision=decision,
                                    comment=comment)
    return timesheets.decide_task(db, actor=actor, task_id=task_id, decision=decision,
                                  comment=comment)
