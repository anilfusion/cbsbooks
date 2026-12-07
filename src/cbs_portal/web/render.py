"""Small helpers shared by the route modules."""

from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse

from cbs_portal.models.identity import User
from cbs_portal.security.csrf import get_csrf_token


def render(
    request: Request,
    template_name: str,
    user: User,
    *,
    status_code: int = 200,
    **context: Any,
) -> HTMLResponse:
    # The parameter is named template_name so pages can pass their own `template=` object.
    # user_tz drives the localtime filter: every date and time is shown in the viewer's zone.
    data = {"user": user, "user_tz": user.timezone, "csrf_token": get_csrf_token(request),
            **context}
    return request.app.state.templates.TemplateResponse(
        request=request, name=template_name, context=data, status_code=status_code
    )


def form_text(form, key: str) -> str:
    return str(form.get(key, "") or "").strip()


def form_opt(form, key: str) -> str | None:
    return form_text(form, key) or None
