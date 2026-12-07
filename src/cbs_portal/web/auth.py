"""Login, logout and the home redirect."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.identity import Role, User
from cbs_portal.security.csrf import get_csrf_token, verify_csrf
from cbs_portal.security.passwords import verify_password
from cbs_portal.security.rbac import current_user
from cbs_portal.web.deps import get_db

router = APIRouter()


def home_path(roles: set[str]) -> str:
    if Role.ADMIN in roles:
        return "/admin/"
    if roles & {Role.INTERNAL, Role.FINANCE, Role.APPROVER}:
        return "/internal/"
    return "/contractor/"


def _render_login(request: Request, error: str | None, status_code: int = 200) -> HTMLResponse:
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"csrf_token": get_csrf_token(request), "error": error},
        status_code=status_code,
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    return _render_login(request, error=None)


@router.post("/login")
async def login(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    verify_csrf(request, form.get("csrf_token"))

    email = str(form.get("email", "")).strip().lower()
    password = str(form.get("password", ""))
    user = db.scalar(select(User).where(User.email == email))

    if (
        user is None
        or not user.is_active
        or not user.password_hash
        or not verify_password(user.password_hash, password)
    ):
        return _render_login(request, error="Email or password is incorrect", status_code=401)

    # A fresh session on login prevents session fixation.
    request.session.clear()
    request.session["user_id"] = str(user.id)
    user.last_login_at = datetime.now(UTC)
    db.commit()
    return RedirectResponse(home_path(user.role_names), status_code=303)


@router.post("/logout")
async def logout(request: Request):
    form = await request.form()
    verify_csrf(request, form.get("csrf_token"))
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/")
def home(user: User = Depends(current_user)):
    return RedirectResponse(home_path(user.role_names), status_code=303)
