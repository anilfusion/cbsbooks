"""Admin area: approval chains and timesheet management (view, correct, reopen)."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.approvals import ApprovalStep, ApprovalTemplate
from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.timesheets import Timesheet, TimesheetEntry
from cbs_portal.security.errors import NotFound
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import approvals, projects, timesheets, workflow
from cbs_portal.web.deps import get_db, verify_form_csrf
from cbs_portal.web.render import form_opt, form_text, render

router = APIRouter(prefix="/admin")
AdminUser = Annotated[User, Depends(require_any_role(Role.ADMIN))]
CSRF = [Depends(verify_form_csrf)]


# ---- approval chains ---------------------------------------------------------

def _template_context(db: Session) -> dict:
    return {
        "entity_options": [("TIMESHEET", "Timesheets"), ("INVOICE", "Invoices")],
        "contractor_options": [("", "- everyone -")] + [
            (str(p.user_id), p.legal_name)
            for p in db.scalars(select(ContractorProfile)).all()
        ],
        "project_options": [("", "- all projects -")] + [
            (str(p.id), f"{p.code} {p.name}") for p in projects.list_projects(db)
        ],
    }


@router.get("/approval-templates")
def templates_list(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    templates = list(db.scalars(select(ApprovalTemplate).order_by(
        ApprovalTemplate.entity_type, ApprovalTemplate.name)).all())
    return render(request, "admin_approval_templates.html", user, templates=templates)


@router.get("/approval-templates/new")
def template_new(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    return render(request, "admin_approval_template_new.html", user, values={},
                  **_template_context(db))


@router.post("/approval-templates/new", dependencies=CSRF)
async def template_create(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        template = approvals.create_template(
            db,
            actor=user,
            name=form_text(form, "name"),
            entity_type=form_text(form, "entity_type"),
            is_default=form.get("is_default") == "on",
            contractor_user_id=_uuid_or_none(form_opt(form, "contractor_user_id")),
            project_id=_uuid_or_none(form_opt(form, "project_id")),
        )
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_approval_template_new.html", user, status_code=400,
                      error=str(exc), values=dict(form), **_template_context(db))
    return RedirectResponse(f"/admin/approval-templates/{template.id}?saved=1", status_code=303)


def _uuid_or_none(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("Invalid selection") from exc


def _template_detail(request: Request, db: Session, user: User, template: ApprovalTemplate,
                     status_code: int = 200, error: str | None = None) -> HTMLResponse:
    return render(request, "admin_approval_template.html", user, status_code=status_code,
                  error=error, template=template, candidates=approvals.approver_candidates(db))


@router.get("/approval-templates/{template_id}")
def template_detail(request: Request, template_id: uuid.UUID, user: AdminUser,
                    db: Session = Depends(get_db)):
    template = db.get(ApprovalTemplate, template_id)
    if template is None:
        raise NotFound()
    return _template_detail(request, db, user, template)


@router.post("/approval-templates/{template_id}/steps", dependencies=CSRF)
async def step_add(request: Request, template_id: uuid.UUID, user: AdminUser,
                   db: Session = Depends(get_db)):
    template = db.get(ApprovalTemplate, template_id)
    if template is None:
        raise NotFound()
    form = await request.form()
    try:
        approver_ids = [uuid.UUID(v) for v in form.getlist("approver_ids")]
        approvals.add_step(
            db,
            actor=user,
            template=template,
            name=form_text(form, "name"),
            rule=form_text(form, "rule"),
            approver_ids=approver_ids,
        )
    except ValueError as exc:
        db.rollback()
        return _template_detail(request, db, user, template, status_code=400, error=str(exc))
    return RedirectResponse(f"/admin/approval-templates/{template_id}?saved=1", status_code=303)


@router.post("/approval-templates/{template_id}/delete", dependencies=CSRF)
def template_delete(request: Request, template_id: uuid.UUID, user: AdminUser,
                    db: Session = Depends(get_db)):
    template = db.get(ApprovalTemplate, template_id)
    if template is None:
        raise NotFound()
    try:
        approvals.delete_template(db, actor=user, template=template)
    except ValueError as exc:
        db.rollback()
        template = db.get(ApprovalTemplate, template_id)
        return _template_detail(request, db, user, template, status_code=400, error=str(exc))
    return RedirectResponse("/admin/approval-templates?deleted=1", status_code=303)


@router.post("/approval-steps/{step_id}/remove", dependencies=CSRF)
def step_remove(request: Request, step_id: uuid.UUID, user: AdminUser,
                db: Session = Depends(get_db)):
    step = db.get(ApprovalStep, step_id)
    if step is None:
        raise NotFound()
    template_id = step.template_id
    approvals.remove_step(db, actor=user, step=step)
    return RedirectResponse(f"/admin/approval-templates/{template_id}?saved=1", status_code=303)


# ---- timesheet management ---------------------------------------------------

def _detail_context(db: Session, timesheet: Timesheet) -> dict:
    current = timesheets.current_round(db, timesheet)
    return {
        "timesheet": timesheet,
        "chain": approvals.chain_view(db, current),
        "chain_name": approvals.chain_name(db, current),
        "round_status": current.status if current else None,
        "history": workflow.history(db, "TIMESHEET", timesheet.id),
        "is_admin": True,
        "base": "/admin",
        "project_options": [(str(p.id), f"{p.code} {p.name}")
                            for p in projects.list_projects(db) if p.status == "ACTIVE"],
    }


@router.get("/timesheets")
def timesheets_list(request: Request, user: AdminUser, db: Session = Depends(get_db),
                    status: str | None = None):
    status = status or None
    return render(request, "timesheet_list.html", user, base="/admin",
                  rows=timesheets.list_timesheets(db, user, status=status),
                  status_filter=status or "", statuses=timesheets.STATUSES)


@router.get("/timesheets/{timesheet_id}")
def timesheet_detail(request: Request, timesheet_id: uuid.UUID, user: AdminUser,
                     db: Session = Depends(get_db)):
    timesheet = timesheets.get_timesheet_for_viewer(db, user, timesheet_id)
    return render(request, "timesheet_detail.html", user, values={},
                  **_detail_context(db, timesheet))


@router.post("/timesheets/{timesheet_id}/entries", dependencies=CSRF)
async def timesheet_entry_add(request: Request, timesheet_id: uuid.UUID, user: AdminUser,
                              db: Session = Depends(get_db)):
    timesheet = timesheets.get_timesheet_for_viewer(db, user, timesheet_id)
    form = await request.form()
    try:
        timesheets.add_entry(
            db,
            actor=user,
            timesheet=timesheet,
            work_date=date.fromisoformat(form_text(form, "work_date")),
            project_id=uuid.UUID(form_text(form, "project_id")),
            hours=form_text(form, "hours"),
            task=form_text(form, "task"),
            description=form_opt(form, "description"),
            billable=form.get("billable") == "on",
        )
    except ValueError as exc:
        db.rollback()
        timesheet = db.get(Timesheet, timesheet_id)
        return render(request, "timesheet_detail.html", user, status_code=400, error=str(exc),
                      values=dict(form), **_detail_context(db, timesheet))
    return RedirectResponse(f"/admin/timesheets/{timesheet_id}?saved=1", status_code=303)


@router.post("/entries/{entry_id}/delete", dependencies=CSRF)
def timesheet_entry_delete(request: Request, entry_id: uuid.UUID, user: AdminUser,
                           db: Session = Depends(get_db)):
    entry = db.get(TimesheetEntry, entry_id)
    if entry is None:
        raise NotFound()
    timesheet_id = entry.timesheet_id
    try:
        timesheets.delete_entry(db, actor=user, entry=entry)
    except ValueError as exc:
        db.rollback()
        timesheet = db.get(Timesheet, timesheet_id)
        return render(request, "timesheet_detail.html", user, status_code=400, error=str(exc),
                      values={}, **_detail_context(db, timesheet))
    return RedirectResponse(f"/admin/timesheets/{timesheet_id}?saved=1", status_code=303)


@router.post("/timesheets/{timesheet_id}/reopen", dependencies=CSRF)
async def timesheet_reopen(request: Request, timesheet_id: uuid.UUID, user: AdminUser,
                           db: Session = Depends(get_db)):
    timesheet = db.get(Timesheet, timesheet_id)
    if timesheet is None:
        raise NotFound()
    form = await request.form()
    try:
        timesheets.admin_reopen(db, actor=user, timesheet=timesheet,
                                reason=form_text(form, "reason"))
    except ValueError as exc:
        db.rollback()
        timesheet = db.get(Timesheet, timesheet_id)
        return render(request, "timesheet_detail.html", user, status_code=400, error=str(exc),
                      values={}, **_detail_context(db, timesheet))
    return RedirectResponse(f"/admin/timesheets/{timesheet_id}?saved=1", status_code=303)

