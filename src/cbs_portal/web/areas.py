"""The three portal areas. Phase 1 shows a placeholder home page per area; features arrive in later phases."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from cbs_portal.models.identity import Role, User
from cbs_portal.security.csrf import get_csrf_token
from cbs_portal.security.rbac import require_any_role
from cbs_portal.services.headlines import SOURCE_NAME, top_headlines

router = APIRouter()


def _render_area(request: Request, user: User, title: str) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="portal_home.html",
        context={
            "area": title,
            "user": user,
            "roles": sorted(user.role_names),
            "csrf_token": get_csrf_token(request),
            "headlines": top_headlines(5),
            "headline_source": SOURCE_NAME,
        },
    )


@router.get("/admin/", response_class=HTMLResponse)
def admin_home(
    request: Request, user: User = Depends(require_any_role(Role.ADMIN))
) -> HTMLResponse:
    return _render_area(request, user, "Admin portal")


@router.get("/internal/", response_class=HTMLResponse)
def internal_home(
    request: Request,
    user: User = Depends(require_any_role(Role.INTERNAL, Role.FINANCE, Role.APPROVER, Role.ADMIN)),
) -> HTMLResponse:
    return _render_area(request, user, "Internal portal")


@router.get("/contractor/", response_class=HTMLResponse)
def contractor_home(
    request: Request, user: User = Depends(require_any_role(Role.CONTRACTOR))
) -> HTMLResponse:
    return _render_area(request, user, "Contractor portal")
