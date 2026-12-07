"""phase 4 invoices

Revision ID: be14d6d258ce
Revises: de5ecfe4847e
Create Date: 2026-12-06 16:26:30.024916
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = 'be14d6d258ce'
down_revision: str | None = 'de5ecfe4847e'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('invoices',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('invoice_number', sa.String(length=30), nullable=False),
    sa.Column('user_id', sa.Uuid(), nullable=False),
    sa.Column('period_start', sa.Date(), nullable=False),
    sa.Column('period_end', sa.Date(), nullable=False),
    sa.Column('currency', sa.String(length=3), nullable=False),
    sa.Column('subtotal', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False),
    sa.Column('tax_amount', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False),
    sa.Column('total_amount', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False),
    sa.Column('amount_paid', sa.Numeric(precision=12, scale=2), server_default='0', nullable=False),
    sa.Column('status', sa.String(length=30), server_default='DRAFT', nullable=False),
    sa.Column('current_instance_id', sa.Uuid(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('decision_comment', sa.Text(), nullable=True),
    sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('paid_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('version', sa.Integer(), server_default='1', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('DRAFT','SUBMITTED','RETURNED','APPROVED','PAYMENT_IN_PROGRESS','PAID','REJECTED','CANCELLED')", name='ck_invoice_status'),
    sa.CheckConstraint('period_end >= period_start', name='ck_invoice_period'),
    sa.CheckConstraint('total_amount = subtotal + tax_amount', name='ck_invoice_total'),
    sa.ForeignKeyConstraint(['current_instance_id'], ['approval_instances.id'], ),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('invoice_number')
    )
    op.create_index('ix_invoices_status_submitted', 'invoices', ['status', 'submitted_at'], unique=False)
    op.create_index('ix_invoices_user_status', 'invoices', ['user_id', 'status'], unique=False)
    op.create_table('invoice_revisions',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('invoice_id', sa.Uuid(), nullable=False),
    sa.Column('revision_no', sa.Integer(), nullable=False),
    sa.Column('snapshot', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('reason', sa.String(length=20), nullable=False),
    sa.Column('created_by', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("reason IN ('CREATED', 'EDITED', 'SUBMITTED', 'RESUBMITTED')", name='ck_revision_reason'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('invoice_id', 'revision_no', name='uq_invoice_revision_no')
    )
    op.create_table('invoice_lines',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('invoice_id', sa.Uuid(), nullable=False),
    sa.Column('line_no', sa.Integer(), nullable=False),
    sa.Column('line_type', sa.String(length=20), nullable=False),
    sa.Column('timesheet_entry_id', sa.Uuid(), nullable=True),
    sa.Column('project_id', sa.Uuid(), nullable=True),
    sa.Column('work_date', sa.Date(), nullable=True),
    sa.Column('description', sa.String(length=500), nullable=False),
    sa.Column('quantity', sa.Numeric(precision=8, scale=2), nullable=False),
    sa.Column('unit_rate', sa.Numeric(precision=10, scale=2), nullable=False),
    sa.Column('amount', sa.Numeric(precision=12, scale=2), nullable=False),
    sa.CheckConstraint("line_type <> 'TIMESHEET' OR timesheet_entry_id IS NOT NULL", name='ck_line_entry_required'),
    sa.CheckConstraint("line_type IN ('TIMESHEET', 'ADJUSTMENT')", name='ck_line_type'),
    sa.CheckConstraint('amount >= 0', name='ck_line_amount'),
    sa.CheckConstraint('quantity > 0', name='ck_line_quantity'),
    sa.ForeignKeyConstraint(['invoice_id'], ['invoices.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ),
    sa.ForeignKeyConstraint(['timesheet_entry_id'], ['timesheet_entries.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('invoice_id', 'line_no', name='uq_invoice_line_no')
    )
    op.create_index('uq_invoice_line_entry', 'invoice_lines', ['timesheet_entry_id'], unique=True, postgresql_where=sa.text('timesheet_entry_id IS NOT NULL'))
    # ### end Alembic commands ###

    # Objects the ORM cannot express: a number sequence, and a trigger that refuses any change
    # to invoice lines unless the invoice is still editable (the database backstop for "no change
    # after approval").
    op.execute("CREATE SEQUENCE IF NOT EXISTS invoice_number_seq START 1")
    op.execute(
        """
        CREATE OR REPLACE FUNCTION invoice_lines_guard() RETURNS trigger AS $$
        DECLARE
            inv_id uuid;
            inv_status text;
        BEGIN
            IF TG_OP = 'DELETE' THEN inv_id := OLD.invoice_id; ELSE inv_id := NEW.invoice_id; END IF;
            SELECT status INTO inv_status FROM invoices WHERE id = inv_id;
            IF inv_status IS NULL OR inv_status NOT IN ('DRAFT', 'SUBMITTED', 'RETURNED') THEN
                RAISE EXCEPTION 'invoice lines are locked (invoice status: %)', inv_status
                    USING ERRCODE = 'check_violation';
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "CREATE TRIGGER trg_invoice_lines_guard BEFORE INSERT OR UPDATE OR DELETE "
        "ON invoice_lines FOR EACH ROW EXECUTE FUNCTION invoice_lines_guard()"
    )
    # ### commands auto generated by Alembic - please adjust! ###



def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_invoice_lines_guard ON invoice_lines")
    op.execute("DROP FUNCTION IF EXISTS invoice_lines_guard()")
    op.execute("DROP SEQUENCE IF EXISTS invoice_number_seq")
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_index('uq_invoice_line_entry', table_name='invoice_lines', postgresql_where=sa.text('timesheet_entry_id IS NOT NULL'))
    op.drop_table('invoice_lines')
    op.drop_table('invoice_revisions')
    op.drop_index('ix_invoices_user_status', table_name='invoices')
    op.drop_index('ix_invoices_status_submitted', table_name='invoices')
    op.drop_table('invoices')
    # ### end Alembic commands ###
