"""CSRF protection for form posts: a random token kept in the session and echoed in each form."""

import secrets

from fastapi import Request

from cbs_portal.security.errors import Forbidden


def get_csrf_token(request: Request) -> str:
    token = request.session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf_token"] = token
    return token


def verify_csrf(request: Request, submitted: object) -> None:
    expected = request.session.get("csrf_token")
    if not expected or not isinstance(submitted, str):
        raise Forbidden("Missing or invalid security token")
    if not secrets.compare_digest(submitted, expected):
        raise Forbidden("Missing or invalid security token")
