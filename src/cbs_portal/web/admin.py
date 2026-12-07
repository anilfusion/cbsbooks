"""Admin area: users and roles, contractor profiles, vendors, projects and assignments."""

import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.models.projects import Project, ProjectAssignment
from cbs_portal.security.errors import NotFound
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services import contractors, projects, users, vendors
from cbs_portal.timeutil import timezone_options
from cbs_portal.web.deps import get_db, verify_form_csrf
from cbs_portal.web.render import form_opt, form_text, render

router = APIRouter(prefix="/admin")
AdminUser = Annotated[User, Depends(require_any_role(Role.ADMIN))]
CSRF = [Depends(verify_form_csrf)]


def _status_options(values) -> list[tuple[str, str]]:
    return [(v, v) for v in values]


def _parse_date(value: str | None, field: str, required: bool = False) -> date | None:
    if not value:
        if required:
            raise ValueError(f"{field} is required")
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid date") from exc


def _parse_decimal(value: str | None, field: str) -> Decimal | None:
    if not value:
        return None
    try:
        return Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f"{field} must be a number") from exc


def _parse_uuid(value: str | None) -> uuid.UUID | None:
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("Invalid selection") from exc


def _contractor_data(form) -> contractors.ContractorData:
    return contractors.ContractorData(
        legal_name=form_text(form, "legal_name"),
        phone=form_opt(form, "phone"),
        engagement_type=form_text(form, "engagement_type") or "CONTRACT",
        default_hourly_rate=_parse_decimal(form_opt(form, "default_hourly_rate"), "Hourly rate"),
        default_currency=form_text(form, "default_currency") or "USD",
        manager_user_id=_parse_uuid(form_opt(form, "manager_user_id")),
        start_date=_parse_date(form_opt(form, "start_date"), "Start date", required=True),
        end_date=_parse_date(form_opt(form, "end_date"), "End date"),
        status=form_text(form, "status") or "ACTIVE",
    )


def _parse_roles(values: list[str]) -> list[Role]:
    try:
        return [Role(v) for v in values]
    except ValueError as exc:
        raise ValueError("Unknown role selected") from exc


def _user_form_context(db: Session, user_obj: User | None) -> dict:
    managers = [u for u in users.list_users(db) if u.role_names & {"ADMIN", "INTERNAL"}]
    profile = db.get(ContractorProfile, user_obj.id) if user_obj is not None else None
    return {
        "target": user_obj,
        "profile": profile,
        "roles_all": [r.value for r in Role],
        "engagement_options": [(t, t) for t in contractors.ENGAGEMENT_TYPES],
        "status_options": [(s, s) for s in contractors.PROFILE_STATUSES],
        "manager_options": [("", "- none -")] + [(str(m.id), m.full_name) for m in managers],
        "timezone_options": timezone_options(),
    }


# ---- users -----------------------------------------------------------------

@router.get("/users")
def users_list(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    return render(request, "admin_users.html", user, all_users=users.list_users(db))


@router.get("/users/new")
def user_new(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    # New users default to the admin's own zone; the admin changes it if the person is elsewhere.
    return render(request, "admin_user_form.html", user,
                  values={"timezone": user.timezone}, checked_roles=[],
                  **_user_form_context(db, None))


@router.post("/users/new", dependencies=CSRF)
async def user_create(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        roles = _parse_roles(form.getlist("roles"))
        created = users.create_user(
            db,
            actor=user,
            email=form_text(form, "email"),
            full_name=form_text(form, "full_name"),
            password=str(form.get("password", "")),
            roles=roles,
            timezone=form_text(form, "timezone"),
        )
        if Role.CONTRACTOR in roles:
            contractors.upsert_profile(db, actor=user, user=created, data=_contractor_data(form))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_user_form.html", user, status_code=400, error=str(exc),
                      values=dict(form), checked_roles=form.getlist("roles"),
                      **_user_form_context(db, None))
    # Save before redirecting, so the new user's page exists when the browser opens it.
    db.commit()
    return RedirectResponse(f"/admin/users/{created.id}", status_code=303)


@router.get("/users/{user_id}")
def user_edit(request: Request, user_id: uuid.UUID, user: AdminUser,
              db: Session = Depends(get_db)):
    target = users.get_user(db, user_id)
    if target is None:
        raise NotFound()
    values = {"full_name": target.full_name, "email": target.email,
              "timezone": target.timezone}
    return render(request, "admin_user_form.html", user, values=values,
                  checked_roles=sorted(target.role_names), **_user_form_context(db, target))


@router.post("/users/{user_id}", dependencies=CSRF)
async def user_update(request: Request, user_id: uuid.UUID, user: AdminUser,
                      db: Session = Depends(get_db)):
    target = users.get_user(db, user_id)
    if target is None:
        raise NotFound()
    form = await request.form()
    try:
        roles = _parse_roles(form.getlist("roles"))
        users.update_user(
            db,
            actor=user,
            user=target,
            full_name=form_text(form, "full_name"),
            roles=roles,
            is_active=form.get("is_active") == "on",
            new_password=str(form.get("password", "")) or None,
            timezone=form_text(form, "timezone"),
        )
        if Role.CONTRACTOR in roles:
            contractors.upsert_profile(db, actor=user, user=target, data=_contractor_data(form))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_user_form.html", user, status_code=400, error=str(exc),
                      values=dict(form), checked_roles=form.getlist("roles"),
                      **_user_form_context(db, target))
    db.commit()
    return RedirectResponse(f"/admin/users/{user_id}?saved=1", status_code=303)


# ---- vendors ---------------------------------------------------------------

def _vendor_fields(form) -> dict:
    return {"code": form_text(form, "code"), "name": form_text(form, "name"),
            "email": form_opt(form, "email"), "phone": form_opt(form, "phone"),
            "tax_reference": form_opt(form, "tax_reference"),
            "status": form_text(form, "status") or "ACTIVE"}


@router.get("/vendors")
def vendors_list(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    return render(request, "admin_vendors.html", user, all_vendors=vendors.list_vendors(db))


@router.get("/vendors/new")
def vendor_new(request: Request, user: AdminUser):
    return render(request, "admin_vendor_form.html", user, vendor=None, values={},
                  status_options=_status_options(vendors.VENDOR_STATUSES))


@router.post("/vendors/new", dependencies=CSRF)
async def vendor_create(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        vendor = vendors.save_vendor(db, actor=user, vendor=None, **_vendor_fields(form))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_vendor_form.html", user, vendor=None, status_code=400,
                      error=str(exc), values=dict(form), status_options=_status_options(vendors.VENDOR_STATUSES))
    db.commit()
    return RedirectResponse(f"/admin/vendors/{vendor.id}?saved=1", status_code=303)


@router.get("/vendors/{vendor_id}")
def vendor_edit(request: Request, vendor_id: uuid.UUID, user: AdminUser,
                db: Session = Depends(get_db)):
    vendor = vendors.get_vendor(db, vendor_id)
    return render(request, "admin_vendor_form.html", user, vendor=vendor, values={},
                  status_options=_status_options(vendors.VENDOR_STATUSES))


@router.post("/vendors/{vendor_id}", dependencies=CSRF)
async def vendor_update(request: Request, vendor_id: uuid.UUID, user: AdminUser,
                        db: Session = Depends(get_db)):
    vendor = vendors.get_vendor(db, vendor_id)
    form = await request.form()
    try:
        vendors.save_vendor(db, actor=user, vendor=vendor, **_vendor_fields(form))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_vendor_form.html", user, vendor=vendor, status_code=400,
                      error=str(exc), values=dict(form), status_options=_status_options(vendors.VENDOR_STATUSES))
    db.commit()
    return RedirectResponse(f"/admin/vendors/{vendor_id}?saved=1", status_code=303)


# ---- projects and assignments ---------------------------------------------

def _project_fields(form) -> dict:
    return {
        "code": form_text(form, "code"),
        "name": form_text(form, "name"),
        "vendor_id": _parse_uuid(form_opt(form, "vendor_id")),
        "billable": form.get("billable") == "on",
        "status": form_text(form, "status") or "PLANNED",
        "start_date": _parse_date(form_opt(form, "start_date"), "Start date"),
        "end_date": _parse_date(form_opt(form, "end_date"), "End date"),
    }


def _project_context(db: Session, project: Project | None) -> dict:
    contractor_users = [u for u in users.list_users(db) if Role.CONTRACTOR.value in u.role_names]
    return {
        "project": project,
        "vendor_options": [("", "- none -")] + [(str(v.id), v.name)
                                               for v in vendors.list_vendors(db)],
        "status_options": _status_options(projects.PROJECT_STATUSES),
        "contractor_options": [("", "- choose -")] + [(str(c.id), c.full_name)
                                                     for c in contractor_users],
        "assignments": projects.list_assignments_for_project(db, project.id) if project else [],
    }


@router.get("/projects")
def projects_list(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    return render(request, "admin_projects.html", user, all_projects=projects.list_projects(db))


@router.get("/projects/new")
def project_new(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    return render(request, "admin_project_form.html", user, values={},
                  **_project_context(db, None))


@router.post("/projects/new", dependencies=CSRF)
async def project_create(request: Request, user: AdminUser, db: Session = Depends(get_db)):
    form = await request.form()
    try:
        project = projects.save_project(db, actor=user, project=None, **_project_fields(form))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_project_form.html", user, status_code=400, error=str(exc),
                      values=dict(form), **_project_context(db, None))
    db.commit()
    return RedirectResponse(f"/admin/projects/{project.id}?saved=1", status_code=303)


@router.get("/projects/{project_id}")
def project_edit(request: Request, project_id: uuid.UUID, user: AdminUser,
                 db: Session = Depends(get_db)):
    project = projects.get_project(db, project_id)
    return render(request, "admin_project_form.html", user, values={},
                  **_project_context(db, project))


@router.post("/projects/{project_id}", dependencies=CSRF)
async def project_update(request: Request, project_id: uuid.UUID, user: AdminUser,
                         db: Session = Depends(get_db)):
    project = projects.get_project(db, project_id)
    form = await request.form()
    try:
        projects.save_project(db, actor=user, project=project, **_project_fields(form))
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_project_form.html", user, status_code=400, error=str(exc),
                      values=dict(form), **_project_context(db, project))
    db.commit()
    return RedirectResponse(f"/admin/projects/{project_id}?saved=1", status_code=303)


@router.post("/projects/{project_id}/assignments", dependencies=CSRF)
async def assignment_add(request: Request, project_id: uuid.UUID, user: AdminUser,
                         db: Session = Depends(get_db)):
    project = projects.get_project(db, project_id)
    form = await request.form()
    try:
        projects.add_assignment(
            db,
            actor=user,
            project=project,
            user_id=_parse_uuid(form_opt(form, "user_id")) or uuid.UUID(int=0),
            hourly_rate=_parse_decimal(form_opt(form, "hourly_rate"), "Hourly rate"),
            currency=form_text(form, "currency") or "USD",
            start_date=_parse_date(form_opt(form, "start_date"), "Start date", required=True),
            end_date=_parse_date(form_opt(form, "end_date"), "End date"),
        )
    except ValueError as exc:
        db.rollback()
        return render(request, "admin_project_form.html", user, status_code=400, error=str(exc),
                      values={}, **_project_context(db, project))
    db.commit()
    return RedirectResponse(f"/admin/projects/{project_id}?saved=1", status_code=303)


@router.post("/assignments/{assignment_id}/end", dependencies=CSRF)
async def assignment_end(request: Request, assignment_id: uuid.UUID, user: AdminUser,
                         db: Session = Depends(get_db)):
    form = await request.form()
    assignment = None
    try:
        assignment = db.get(ProjectAssignment, assignment_id)
        if assignment is None:
            raise NotFound()
        projects.end_assignment(
            db, actor=user, assignment_id=assignment_id,
            end_date=_parse_date(form_opt(form, "end_date"), "End date", required=True),
        )
    except ValueError as exc:
        db.rollback()
        target = db.get(Project, assignment.project_id) if assignment else None
        if target is None:
            raise NotFound() from exc
        return render(request, "admin_project_form.html", user, status_code=400, error=str(exc),
                      values={}, **_project_context(db, target))
    db.commit()
    return RedirectResponse(f"/admin/projects/{assignment.project_id}?saved=1", status_code=303)
