"""User management. Only admins may call these from the UI (enforced in the admin routes)."""

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from cbs_portal.models.identity import Role, User, UserRole
from cbs_portal.security.passwords import hash_password
from cbs_portal.services import audit
from cbs_portal.timeutil import DEFAULT_TIMEZONE, validate_timezone

MIN_PASSWORD_LENGTH = 12


def normalize_email(email: str) -> str:
    return email.strip().lower()


def validate_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")


def get_user(db: Session, user_id: uuid.UUID) -> User | None:
    return db.get(User, user_id)


def list_users(db: Session) -> list[User]:
    return list(db.scalars(select(User).order_by(User.full_name)).all())


def create_user(
    db: Session,
    *,
    actor: User | None = None,
    email: str,
    full_name: str,
    password: str,
    roles: Iterable[Role],
    timezone: str = DEFAULT_TIMEZONE,
) -> User:
    timezone = validate_timezone(timezone)
    email = normalize_email(email)
    if not email or "@" not in email:
        raise ValueError("Enter a valid email address")
    if not full_name.strip():
        raise ValueError("Full name is required")
    validate_password(password)
    if db.scalar(select(User.id).where(User.email == email)):
        raise ValueError("A user with this email already exists")

    user = User(email=email, full_name=full_name.strip(), password_hash=hash_password(password),
                timezone=timezone)
    user.roles = [UserRole(role=role.value) for role in roles]
    db.add(user)
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="USER_CREATED",
        entity_type="USER",
        entity_id=user.id,
        after={"email": email, "roles": sorted(user.role_names), "timezone": timezone},
    )
    return user


def update_user(
    db: Session,
    *,
    actor: User,
    user: User,
    full_name: str,
    roles: Iterable[Role],
    is_active: bool,
    new_password: str | None,
    timezone: str | None = None,
) -> None:
    new_timezone = validate_timezone(timezone) if timezone is not None else user.timezone
    if not full_name.strip():
        raise ValueError("Full name is required")
    new_roles = sorted({r.value for r in roles})
    if user.id == actor.id and Role.ADMIN.value not in new_roles:
        raise ValueError("You cannot remove your own admin role")
    if user.id == actor.id and not is_active:
        raise ValueError("You cannot deactivate your own account")

    before = {
        "full_name": user.full_name,
        "roles": sorted(user.role_names),
        "is_active": user.is_active,
        "timezone": user.timezone,
    }
    user.full_name = full_name.strip()
    user.is_active = is_active
    user.timezone = new_timezone
    user.roles = [UserRole(role=r) for r in new_roles]
    if new_password:
        validate_password(new_password)
        user.password_hash = hash_password(new_password)
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="USER_UPDATED",
        entity_type="USER",
        entity_id=user.id,
        before=before,
        after={
            "full_name": user.full_name,
            "roles": new_roles,
            "is_active": is_active,
            "timezone": new_timezone,
            "password_changed": bool(new_password),
        },
    )
