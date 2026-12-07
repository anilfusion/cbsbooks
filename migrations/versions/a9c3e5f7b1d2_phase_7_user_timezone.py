"""users: time zone for showing and entering dates and times

Revision ID: a9c3e5f7b1d2
Revises: f4a1c9d2b6e8
Create Date: 2026-12-06 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'a9c3e5f7b1d2'
down_revision: str | None = 'f4a1c9d2b6e8'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing users start on UTC; an admin sets each person's zone on their user page.
    op.add_column('users', sa.Column('timezone', sa.String(length=64), nullable=False,
                                     server_default=sa.text("'UTC'")))


def downgrade() -> None:
    op.drop_column('users', 'timezone')
