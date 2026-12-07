"""Shared request dependencies."""

from collections.abc import Iterator

from fastapi import Request
from sqlalchemy.orm import Session

from cbs_portal.security.csrf import verify_csrf


def get_db(request: Request) -> Iterator[Session]:
    """One session per request. Commits when the request succeeds, rolls back when it fails."""
    session = request.app.state.session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


async def verify_form_csrf(request: Request) -> None:
    form = await request.form()
    verify_csrf(request, form.get("csrf_token"))
