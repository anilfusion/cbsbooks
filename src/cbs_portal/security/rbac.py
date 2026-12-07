"""Role-based access: resolves the signed-in user and checks their roles."""

import uuid
from collections.abc import Callable

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from cbs_portal.models.identity import Role, User
from cbs_portal.security.errors import Forbidden, NotAuthenticated
from cbs_portal.web.deps import get_db


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    raw_id = request.session.get("user_id")
    if not raw_id:
        raise NotAuthenticated()
    user = db.get(User, uuid.UUID(raw_id))
    if user is None or not user.is_active:
        request.session.clear()
        raise NotAuthenticated()
    return user


def require_any_role(*allowed: Role) -> Callable[..., User]:
    allowed_names = {r.value for r in allowed}

    def dependency(user: User = Depends(current_user)) -> User:
        if not user.role_names & allowed_names:
            raise Forbidden()
        return user

    return dependency
