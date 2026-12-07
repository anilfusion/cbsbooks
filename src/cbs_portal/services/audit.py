"""Writes audit rows. Called in the same transaction as the change it records. Admins read them."""

import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from cbs_portal.models.audit import AuditLog
from cbs_portal.models.identity import Role, User
from cbs_portal.security.errors import Forbidden
from cbs_portal.timeutil import start_of_day_utc

AUDIT_READERS = frozenset({Role.ADMIN})
PAGE_LIMIT = 200
# Keys that must never be shown, even if a future change writes them into an audit row.
SENSITIVE_KEYS = frozenset({"account_number", "routing_number", "full_account_number",
                            "password", "password_hash", "bank_data_key", "token"})


def record(
    db: Session,
    *,
    actor: User | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None = None,
    reason: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
) -> None:
    db.add(
        AuditLog(
            actor_id=actor.id if actor is not None else None,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            reason=reason,
            before_data=before,
            after_data=after,
        )
    )


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("[redacted]" if k in SENSITIVE_KEYS else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


@dataclass(frozen=True)
class AuditFilter:
    entity_type: str | None = None
    action: str | None = None
    actor: str | None = None       # matches part of the name or email
    entity_id: uuid.UUID | None = None
    date_from: date | None = None      # calendar days in `tz`, both inclusive
    date_to: date | None = None
    tz: str = "UTC"


@dataclass(frozen=True)
class AuditRow:
    entry: AuditLog
    actor_label: str


def search(db: Session, actor: User, flt: AuditFilter) -> tuple[list[AuditRow], bool]:
    """Newest first. Returns the rows and whether more matched than the page shows."""
    if not actor.role_names & {r.value for r in AUDIT_READERS}:
        raise Forbidden()
    stmt = (select(AuditLog, User.full_name, User.email)
            .outerjoin(User, User.id == AuditLog.actor_id))
    if flt.entity_type:
        stmt = stmt.where(AuditLog.entity_type == flt.entity_type)
    if flt.action:
        stmt = stmt.where(AuditLog.action == flt.action)
    if flt.entity_id:
        stmt = stmt.where(AuditLog.entity_id == flt.entity_id)
    if flt.actor:
        pattern = f"%{flt.actor}%"
        stmt = stmt.where(or_(User.full_name.ilike(pattern), User.email.ilike(pattern)))
    if flt.date_from:
        stmt = stmt.where(AuditLog.occurred_at >= start_of_day_utc(flt.date_from, flt.tz))
    if flt.date_to:
        next_day = flt.date_to + timedelta(days=1)
        stmt = stmt.where(AuditLog.occurred_at < start_of_day_utc(next_day, flt.tz))
    stmt = stmt.order_by(AuditLog.occurred_at.desc(), AuditLog.id.desc())
    found = db.execute(stmt.limit(PAGE_LIMIT + 1)).all()
    rows = [AuditRow(entry=entry, actor_label=(name or email or "System"))
            for entry, name, email in found[:PAGE_LIMIT]]
    return rows, len(found) > PAGE_LIMIT
