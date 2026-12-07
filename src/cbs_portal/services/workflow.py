"""Status history writer. Called in the same transaction as the status change."""

import uuid

from sqlalchemy.orm import Session

from cbs_portal.models.identity import User
from cbs_portal.models.workflow import WorkflowEvent


def record_transition(
    db: Session,
    *,
    entity_type: str,
    entity_id: uuid.UUID,
    from_status: str | None,
    to_status: str,
    actor: User | None,
    comment: str | None = None,
) -> None:
    db.add(
        WorkflowEvent(
            entity_type=entity_type,
            entity_id=entity_id,
            from_status=from_status,
            to_status=to_status,
            actor_id=actor.id if actor is not None else None,
            comment=comment,
        )
    )


def history(db: Session, entity_type: str, entity_id: uuid.UUID) -> list[WorkflowEvent]:
    from sqlalchemy import select

    return list(
        db.scalars(
            select(WorkflowEvent)
            .where(WorkflowEvent.entity_type == entity_type, WorkflowEvent.entity_id == entity_id)
            .order_by(WorkflowEvent.occurred_at, WorkflowEvent.id)
        ).all()
    )
