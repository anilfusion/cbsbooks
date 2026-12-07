"""timesheet entries: required task

Revision ID: e2b7c4f1a9d3
Revises: d8f3a1c6e204
Create Date: 2026-12-06 19:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'e2b7c4f1a9d3'
down_revision: str | None = 'd8f3a1c6e204'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('timesheet_entries', sa.Column('task', sa.String(length=200), nullable=True))
    # Existing hours get their description as the task, so every row has one before it is required.
    op.execute(
        "UPDATE timesheet_entries SET task = COALESCE(NULLIF(btrim(description), ''), 'Not recorded') "
        "WHERE task IS NULL"
    )
    op.alter_column('timesheet_entries', 'task', nullable=False)
    op.create_check_constraint('ck_entry_task_present', 'timesheet_entries',
                               'length(btrim(task)) > 0')


def downgrade() -> None:
    op.drop_constraint('ck_entry_task_present', 'timesheet_entries', type_='check')
    op.drop_column('timesheet_entries', 'task')
