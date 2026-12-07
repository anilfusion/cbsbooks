"""invoices: TDS at 10% of subtotal and net pay

Revision ID: f4a1c9d2b6e8
Revises: e2b7c4f1a9d3
Create Date: 2026-12-06 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'f4a1c9d2b6e8'
down_revision: str | None = 'e2b7c4f1a9d3'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('invoices', sa.Column('tds_amount', sa.Numeric(12, 2),
                                        server_default='0', nullable=True))
    op.add_column('invoices', sa.Column('net_payable', sa.Numeric(12, 2),
                                        server_default='0', nullable=True))
    # Backfill: TDS is 10% of subtotal, rounded half-up to the cent; net pay is total less TDS.
    op.execute(
        "UPDATE invoices SET tds_amount = ROUND(subtotal * 0.10, 2), "
        "net_payable = total_amount - ROUND(subtotal * 0.10, 2)"
    )
    op.alter_column('invoices', 'tds_amount', nullable=False)
    op.alter_column('invoices', 'net_payable', nullable=False)
    op.create_check_constraint('ck_invoice_tds', 'invoices',
                               'tds_amount >= 0 AND tds_amount <= subtotal')
    op.create_check_constraint('ck_invoice_net', 'invoices',
                               'net_payable = total_amount - tds_amount')


def downgrade() -> None:
    op.drop_constraint('ck_invoice_net', 'invoices', type_='check')
    op.drop_constraint('ck_invoice_tds', 'invoices', type_='check')
    op.drop_column('invoices', 'net_payable')
    op.drop_column('invoices', 'tds_amount')
