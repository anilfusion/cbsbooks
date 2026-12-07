"""Create one demo user per role for local development. Safe to run more than once.

Usage (after migrations):  uv run python scripts/seed.py

The demo password is DEMO_PASSWORD below, or set CBS_SEED_PASSWORD to use a different one.
These accounts are for local development only; do not seed them into any shared environment.
"""

import os

from sqlalchemy import select

from cbs_portal.config import get_settings
from cbs_portal.db import make_engine, make_session_factory
from cbs_portal.models.identity import Role, User
from cbs_portal.services.users import create_user, normalize_email

DEMO_PASSWORD = "CbsLocal-Demo-2026!"

DEMO_USERS = [
    ("admin@cbs.local", "Admin User", [Role.ADMIN]),
    ("internal@cbs.local", "Internal Team Member", [Role.INTERNAL]),
    ("finance@cbs.local", "Finance User", [Role.FINANCE]),
    ("approver@cbs.local", "Approver User", [Role.APPROVER]),
    ("contractor@cbs.local", "Contractor User", [Role.CONTRACTOR]),
]


def main() -> None:
    password = os.environ.get("CBS_SEED_PASSWORD", DEMO_PASSWORD)
    engine = make_engine(get_settings().database_url)
    session_factory = make_session_factory(engine)

    with session_factory() as db:
        for email, full_name, roles in DEMO_USERS:
            if db.scalar(select(User).where(User.email == normalize_email(email))):
                print(f"exists   {email}")
                continue
            create_user(db, email=email, full_name=full_name, password=password, roles=roles)
            print(f"created  {email}  ({', '.join(r.value for r in roles)})")
        db.commit()
    engine.dispose()


if __name__ == "__main__":
    main()
