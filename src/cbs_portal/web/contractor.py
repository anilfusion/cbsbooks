"""Contractor area: own profile, weekly timesheets. Bank accounts are never shown here."""

import uuid
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from cbs_portal.models.identity import Role, User
from cbs_portal.models.timesheets import TimesheetEntry
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import approvals, contractors, projects, timesheets, workflow
from cbs_portal.timeutil import today_in
from cbs_portal.web.deps import get_db, verify_form_csrf
from cbs_portal.web.render import form_opt, form_text, render

router = APIRouter(prefix="/contractor")
ContractorUser = Annotated[User, Depends(require_any_role(Role.CONTRACTOR))]
CSRF = [Depends(verify_form_csrf)]


def _render_week(
    request: Request,
    db: Session,
    user: User,
    monday: date,
    *,
    status_code: int = 200,
    error: str | None = None,
    values: dict | None = None,
    editing: str | None = None,
    edit_values: dict | None = None,
) -> HTMLResponse:
    timesheet = timesheets.get_timesheet_for_week(db, user.id, monday)
    current = timesheets.current_round(db, timesheet) if timesheet else None
    available = timesheets.assigned_projects_for_week(db, user.id, monday)
    editing_entry = next((e for e in timesheet.entries if str(e.id) == editing),
                         None) if (timesheet and editing) else None
    # An entry may sit on a project that is no longer assigned: keep it selectable while editing.
    edit_projects = available
    if editing_entry and editing_entry.project not in available:
        edit_projects = [editing_entry.project] + available
    return render(
        request,
        "contractor_timesheet_week.html",
        user,
        status_code=status_code,
        error=error,
        values=values or {},
        week=monday,
        week_end=monday + timedelta(days=6),
        prev_week=monday - timedelta(days=7),
        next_week=monday + timedelta(days=7),
        timesheet=timesheet,
        chain=approvals.chain_view(db, current),
        round_status=current.status if current else None,
        history=workflow.history(db, "TIMESHEET", timesheet.id) if timesheet else [],
        projects_available=available,
        editable=timesheet is None or timesheet.status in timesheets.EDITABLE_STATUSES,
        editing=editing_entry.id if editing_entry else None,
        edit_projects=edit_projects,
        edit_values=edit_values or {},
    )


@router.get("/profile")
def my_profile(request: Request, user: ContractorUser, db: Session = Depends(get_db)):
    _, profile = contractors.get_profile_for_viewer(db, user, user.id)
    return render(request, "contractor_profile.html", user, profile=profile,
                  assignments=projects.list_assignments_for_user(db, user.id))


@router.get("/timesheets")
def my_timesheets(request: Request, user: ContractorUser, db: Session = Depends(get_db)):
    return render(request, "contractor_timesheets.html", user,
                  timesheets=timesheets.list_own_timesheets(db, user),
                  this_week=timesheets.week_start_for(today_in(user.timezone)))


@router.get("/timesheets/{week}")
def my_week(request: Request, week: date, user: ContractorUser, db: Session = Depends(get_db),
            edit: str = ""):
    monday = timesheets.week_start_for(week)
    if monday != week:
        return RedirectResponse(f"/contractor/timesheets/{monday.isoformat()}", status_code=303)
    return _render_week(request, db, user, monday, editing=edit or None)


@router.post("/timesheets/{week}/entries", dependencies=CSRF)
async def add_entry(request: Request, week: date, user: ContractorUser,
                    db: Session = Depends(get_db)):
    monday = timesheets.week_start_for(week)
    form = await request.form()
    try:
        work_date = date.fromisoformat(form_text(form, "work_date"))
        project_id = uuid.UUID(form_text(form, "project_id"))
        timesheet = timesheets.get_or_create_timesheet(db, user, monday)
        timesheets.add_entry(
            db,
            actor=user,
            timesheet=timesheet,
            work_date=work_date,
            project_id=project_id,
            hours=form_text(form, "hours"),
            task=form_text(form, "task"),
            description=form_opt(form, "description"),
            billable=form.get("billable") == "on",
        )
    except ValueError as exc:
        db.rollback()
        return _render_week(request, db, user, monday, status_code=400, error=_friendly(exc),
                            values=dict(form))
    return RedirectResponse(f"/contractor/timesheets/{monday.isoformat()}?saved=1",
                            status_code=303)


def _friendly(exc: Exception) -> str:
    return str(exc) if str(exc) else "Check the entry and try again"


@router.post("/entries/{entry_id}/update", dependencies=CSRF)
async def update_entry(request: Request, entry_id: uuid.UUID, user: ContractorUser,
                       db: Session = Depends(get_db)):
    entry = db.get(TimesheetEntry, entry_id)
    if entry is None or entry.timesheet.user_id != user.id:
        from cbs_portal.security.errors import NotFound
        raise NotFound()
    monday = entry.timesheet.week_start
    form = await request.form()
    try:
        timesheets.update_entry(
            db,
            actor=user,
            entry=entry,
            work_date=date.fromisoformat(form_text(form, "work_date")),
            project_id=uuid.UUID(form_text(form, "project_id")),
            hours=form_text(form, "hours"),
            task=form_text(form, "task"),
            description=form_opt(form, "description"),
            billable=form.get("billable") == "on",
        )
    except ValueError as exc:
        db.rollback()
        return _render_week(request, db, user, monday, status_code=400, error=_friendly(exc),
                            editing=str(entry_id), edit_values=dict(form))
    return RedirectResponse(f"/contractor/timesheets/{monday.isoformat()}?saved=1",
                            status_code=303)


@router.post("/entries/{entry_id}/delete", dependencies=CSRF)
def delete_entry(request: Request, entry_id: uuid.UUID, user: ContractorUser,
                 db: Session = Depends(get_db)):
    entry = db.get(TimesheetEntry, entry_id)
    if entry is None:
        from cbs_portal.security.errors import NotFound
        raise NotFound()
    monday = entry.timesheet.week_start
    try:
        timesheets.delete_entry(db, actor=user, entry=entry)
    except ValueError as exc:
        db.rollback()
        return _render_week(request, db, user, monday, status_code=400, error=str(exc))
    return RedirectResponse(f"/contractor/timesheets/{monday.isoformat()}", status_code=303)


@router.post("/timesheets/{week}/submit", dependencies=CSRF)
def submit_week(request: Request, week: date, user: ContractorUser,
                db: Session = Depends(get_db)):
    monday = timesheets.week_start_for(week)
    timesheet = timesheets.get_timesheet_for_week(db, user.id, monday)
    if timesheet is None:
        return _render_week(request, db, user, monday, status_code=400,
                            error="Add at least one entry before submitting")
    try:
        timesheets.submit(db, actor=user, timesheet=timesheet)
    except ValueError as exc:
        db.rollback()
        return _render_week(request, db, user, monday, status_code=400, error=str(exc))
    return RedirectResponse(f"/contractor/timesheets/{monday.isoformat()}?submitted=1",
                            status_code=303)


@router.post("/timesheets/{week}/withdraw", dependencies=CSRF)
def withdraw_week(request: Request, week: date, user: ContractorUser,
                  db: Session = Depends(get_db)):
    monday = timesheets.week_start_for(week)
    timesheet = timesheets.get_timesheet_for_week(db, user.id, monday)
    try:
        if timesheet is None:
            raise ValueError("There is no timesheet for this week")
        timesheets.withdraw(db, actor=user, timesheet=timesheet)
    except ValueError as exc:
        db.rollback()
        return _render_week(request, db, user, monday, status_code=400, error=str(exc))
    return RedirectResponse(f"/contractor/timesheets/{monday.isoformat()}", status_code=303)
