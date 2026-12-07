"""Contractor profiles. Admins create and edit; internal viewers read (audited); contractors read own."""

import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from cbs_portal.models.contractors import ContractorProfile
from cbs_portal.models.identity import Role, User
from cbs_portal.security.errors import Forbidden, NotFound
from cbs_portal.security.permissions import PROFILE_VIEWERS
from cbs_portal.services import audit

ENGAGEMENT_TYPES = ("FULL_TIME", "PART_TIME", "CONTRACT")
PROFILE_STATUSES = ("ACTIVE", "ON_HOLD", "ENDED")


@dataclass(frozen=True)
class ContractorData:
    legal_name: str
    engagement_type: str
    default_currency: str
    start_date: date
    phone: str | None = None
    default_hourly_rate: Decimal | None = None
    manager_user_id: uuid.UUID | None = None
    end_date: date | None = None
    status: str = "ACTIVE"


def validate_contractor_data(data: ContractorData) -> None:
    if not data.legal_name.strip():
        raise ValueError("Legal name is required")
    if data.engagement_type not in ENGAGEMENT_TYPES:
        raise ValueError("Choose an engagement type")
    if data.status not in PROFILE_STATUSES:
        raise ValueError("Choose a valid status")
    currency = data.default_currency.strip().upper()
    if len(currency) != 3 or not currency.isalpha():
        raise ValueError("Currency must be a 3-letter code, e.g. USD")
    if data.default_hourly_rate is not None and data.default_hourly_rate < 0:
        raise ValueError("Hourly rate cannot be negative")
    if data.end_date is not None and data.end_date < data.start_date:
        raise ValueError("End date cannot be before start date")


def _summary(profile: ContractorProfile) -> dict:
    return {
        "employee_code": profile.employee_code,
        "legal_name": profile.legal_name,
        "engagement_type": profile.engagement_type,
        "default_hourly_rate": str(profile.default_hourly_rate)
        if profile.default_hourly_rate is not None
        else None,
        "default_currency": profile.default_currency,
        "status": profile.status,
    }


def _next_employee_code(db: Session) -> str:
    number = db.execute(text("SELECT nextval('contractor_code_seq')")).scalar_one()
    return f"CBS-C-{number:04d}"


def upsert_profile(
    db: Session, *, actor: User, user: User, data: ContractorData
) -> ContractorProfile:
    if Role.CONTRACTOR.value not in user.role_names:
        raise ValueError("Only users with the Contractor role can have a contractor profile")
    validate_contractor_data(data)
    currency = data.default_currency.strip().upper()

    profile = db.get(ContractorProfile, user.id)
    if profile is None:
        profile = ContractorProfile(
            user_id=user.id,
            employee_code=_next_employee_code(db),
            legal_name=data.legal_name.strip(),
            phone=data.phone or None,
            engagement_type=data.engagement_type,
            default_hourly_rate=data.default_hourly_rate,
            default_currency=currency,
            manager_user_id=data.manager_user_id,
            start_date=data.start_date,
            end_date=data.end_date,
            status=data.status,
        )
        db.add(profile)
        db.flush()
        audit.record(
            db,
            actor=actor,
            action="CONTRACTOR_PROFILE_CREATED",
            entity_type="CONTRACTOR",
            entity_id=user.id,
            after=_summary(profile),
        )
        return profile

    before = _summary(profile)
    profile.legal_name = data.legal_name.strip()
    profile.phone = data.phone or None
    profile.engagement_type = data.engagement_type
    profile.default_hourly_rate = data.default_hourly_rate
    profile.default_currency = currency
    profile.manager_user_id = data.manager_user_id
    profile.start_date = data.start_date
    profile.end_date = data.end_date
    profile.status = data.status
    db.flush()
    audit.record(
        db,
        actor=actor,
        action="CONTRACTOR_PROFILE_UPDATED",
        entity_type="CONTRACTOR",
        entity_id=user.id,
        before=before,
        after=_summary(profile),
    )
    return profile


def get_profile_for_viewer(
    db: Session, viewer: User, user_id: uuid.UUID
) -> tuple[User, ContractorProfile]:
    """Own profile: always allowed. Anyone else's: only PROFILE_VIEWERS, and the view is audited."""
    is_self = viewer.id == user_id
    if not is_self and not (viewer.role_names & {r.value for r in PROFILE_VIEWERS}):
        raise Forbidden()
    profile = db.get(ContractorProfile, user_id)
    if profile is None:
        raise NotFound()
    if not is_self:
        audit.record(
            db,
            actor=viewer,
            action="PROFILE_VIEWED",
            entity_type="CONTRACTOR",
            entity_id=user_id,
        )
    return profile.user, profile


def list_contractors(db: Session, viewer: User) -> list[ContractorProfile]:
    if not viewer.role_names & {r.value for r in PROFILE_VIEWERS}:
        raise Forbidden()
    return list(
        db.scalars(
            select(ContractorProfile).join(User, User.id == ContractorProfile.user_id).order_by(
                User.full_name
            )
        ).all()
    )
