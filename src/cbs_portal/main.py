"""FastAPI application factory and entry point."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context
from starlette.middleware.sessions import SessionMiddleware

from cbs_portal.config import Settings, get_settings
from cbs_portal.crypto.bank_cipher import BankCipher
from cbs_portal.db import make_engine, make_session_factory
from cbs_portal.security.errors import Forbidden, NotAuthenticated, NotFound
from cbs_portal.services.storage import LocalStorage
from cbs_portal.timeutil import DATETIME_FORMAT, DEFAULT_TIMEZONE, format_local
from cbs_portal.web import (
    admin,
    admin_timesheets,
    areas,
    attachments,
    audit,
    auth,
    contractor,
    internal,
    invoices,
    money,
)

TEMPLATES_DIR = Path(__file__).parent / "templates"


@pass_context
def _localtime(context, value, fmt: str = DATETIME_FORMAT) -> str:
    """Show a stored UTC time in the zone of the person viewing the page."""
    return format_local(value, context.get("user_tz") or DEFAULT_TIMEZONE, fmt)


def _html_page(title: str, message: str, status_code: int) -> HTMLResponse:
    return HTMLResponse(
        f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{title}</title></head>"
        f"<body style='font-family:sans-serif;padding:2rem'><h1>{title}</h1><p>{message}</p>"
        "<p><a href='/'>Back to the portal</a></p></body></html>",
        status_code=status_code,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="CBS Portal", version="0.1.0")

    engine = make_engine(settings.database_url)
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.templates = Jinja2Templates(directory=TEMPLATES_DIR)
    app.state.templates.env.filters["localtime"] = _localtime
    app.mount("/static", StaticFiles(directory=TEMPLATES_DIR.parent / "static"), name="static")
    app.state.bank_cipher = (
        BankCipher(settings.bank_data_key.get_secret_value(), settings.bank_data_key_id)
        if settings.bank_data_key is not None
        else None
    )
    app.state.storage = LocalStorage(Path(settings.storage_dir))
    app.state.attachment_max_bytes = settings.attachment_max_bytes

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value(),
        session_cookie="cbs_session",
        max_age=8 * 60 * 60,
        same_site="lax",
        https_only=(
            settings.cookie_secure
            if settings.cookie_secure is not None
            else settings.env not in {"local", "test"}
        ),
    )

    routers = (auth.router, areas.router, admin.router, admin_timesheets.router,
               audit.router, internal.router, contractor.router, invoices.contractor_router,
               invoices.internal_router, money.router, attachments.router)
    for router in routers:
        app.include_router(router)

    @app.exception_handler(NotAuthenticated)
    async def _not_authenticated(request, exc):
        return RedirectResponse("/login", status_code=303)

    @app.exception_handler(Forbidden)
    async def _forbidden(request, exc):
        return _html_page("403 - Access denied",
                          "You do not have permission to view this page.", 403)

    @app.exception_handler(NotFound)
    async def _not_found(request, exc):
        return _html_page("404 - Not found", "That record does not exist.", 404)

    @app.get("/health", tags=["system"])
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()
