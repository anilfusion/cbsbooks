"""Audit viewer (admins only): filter the append-only trail by record, action, person and date."""

import json
import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from cbs_portal.models.identity import Role, User
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import audit
from cbs_portal.timeutil import AUDIT_FORMAT, format_local
from cbs_portal.web.deps import get_db
from cbs_portal.web.render import render

router = APIRouter(prefix="/admin")
AdminUser = Annotated[User, Depends(require_any_role(Role.ADMIN))]
ENTITY_TYPES = ("", "USER", "BANK_ACCOUNT", "VENDOR", "PROJECT", "TIMESHEET", "INVOICE",
                "VENDOR_PAYMENT", "CONTRACTOR_PAYMENT", "ATTACHMENT", "REPORT")


def _parse_date(value: str) -> date | None:
    if not value:
        return None
    return date.fromisoformat(value)


def _json(value) -> str:
    if value is None:
        return ""
    return json.dumps(audit.redact(value), indent=2, sort_keys=True, default=str)


@router.get("/audit")
def audit_list(request: Request, user: AdminUser, db: Session = Depends(get_db),
               entity_type: str = "", action: str = "", actor: str = "", entity_id: str = "",
               date_from: str = "", date_to: str = ""):
    error = None
    rows: list = []
    more = False
    try:
        flt = audit.AuditFilter(
            entity_type=entity_type or None, action=action.strip() or None,
            actor=actor.strip() or None,
            entity_id=uuid.UUID(entity_id) if entity_id.strip() else None,
            date_from=_parse_date(date_from), date_to=_parse_date(date_to),
            tz=user.timezone)
    except ValueError:
        error = "Check the record id and dates: dates must look like 2026-12-31."
    else:
        rows, more = audit.search(db, user, flt)
    shown = [{"at": format_local(r.entry.occurred_at, user.timezone, AUDIT_FORMAT),
              "actor": r.actor_label,
              "action": r.entry.action, "entity_type": r.entry.entity_type,
              "entity_id": str(r.entry.entity_id or ""), "reason": r.entry.reason or "",
              "before": _json(r.entry.before_data), "after": _json(r.entry.after_data)}
             for r in rows]
    return render(request, "audit_list.html", user, error=error, rows=shown, more=more,
                  entity_type_options=[(t, t or "All records") for t in ENTITY_TYPES],
                  values={
                      "entity_type": entity_type, "action": action, "actor": actor,
                      "entity_id": entity_id, "date_from": date_from, "date_to": date_to})
