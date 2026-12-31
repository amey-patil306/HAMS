"""EAMS FRS slice 6: calibration / repair swaps, warranty & AMC claims (FR-3.2, FR-5.3)

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('swap',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('primary_id', sa.Integer(), nullable=False),
    sa.Column('standin_id', sa.Integer(), nullable=False),
    sa.Column('reason', sa.String(length=15), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('due_back', sa.Date(), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('primary_department_id', sa.Integer(), nullable=True),
    sa.Column('primary_location_id', sa.Integer(), nullable=True),
    sa.Column('standin_department_id', sa.Integer(), nullable=True),
    sa.Column('standin_location_id', sa.Integer(), nullable=True),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('work_order_id', sa.Integer(), nullable=True),
    sa.Column('started_by_id', sa.Integer(), nullable=True),
    sa.Column('restored_by_id', sa.Integer(), nullable=True),
    sa.Column('restored_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['primary_id'], ['asset.id'], name=op.f('fk_swap_primary_id_asset')),
    sa.ForeignKeyConstraint(['standin_id'], ['asset.id'], name=op.f('fk_swap_standin_id_asset')),
    sa.ForeignKeyConstraint(['primary_department_id'], ['department.id'], name=op.f('fk_swap_primary_department_id_department')),
    sa.ForeignKeyConstraint(['primary_location_id'], ['location.id'], name=op.f('fk_swap_primary_location_id_location')),
    sa.ForeignKeyConstraint(['standin_department_id'], ['department.id'], name=op.f('fk_swap_standin_department_id_department')),
    sa.ForeignKeyConstraint(['standin_location_id'], ['location.id'], name=op.f('fk_swap_standin_location_id_location')),
    sa.ForeignKeyConstraint(['ticket_id'], ['ticket.id'], name=op.f('fk_swap_ticket_id_ticket')),
    sa.ForeignKeyConstraint(['work_order_id'], ['work_order.id'], name=op.f('fk_swap_work_order_id_work_order')),
    sa.ForeignKeyConstraint(['started_by_id'], ['app_user.id'], name=op.f('fk_swap_started_by_id_app_user')),
    sa.ForeignKeyConstraint(['restored_by_id'], ['app_user.id'], name=op.f('fk_swap_restored_by_id_app_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_swap')),
    sa.UniqueConstraint('number', name=op.f('uq_swap_number'))
    )
    with op.batch_alter_table('swap', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_swap_primary_id'), ['primary_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_swap_standin_id'), ['standin_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_swap_status'), ['status'], unique=False)

    op.create_table('service_claim',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('basis', sa.String(length=10), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('contract_id', sa.Integer(), nullable=True),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('vendor_reference', sa.String(length=100), nullable=True),
    sa.Column('logged_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('attended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('amount_claimed', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('amount_recovered', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('outcome_note', sa.Text(), nullable=True),
    sa.Column('logged_by_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_service_claim_asset_id_asset')),
    sa.ForeignKeyConstraint(['contract_id'], ['contract.id'], name=op.f('fk_service_claim_contract_id_contract')),
    sa.ForeignKeyConstraint(['logged_by_id'], ['app_user.id'], name=op.f('fk_service_claim_logged_by_id_app_user')),
    sa.ForeignKeyConstraint(['supplier_id'], ['supplier.id'], name=op.f('fk_service_claim_supplier_id_supplier')),
    sa.ForeignKeyConstraint(['ticket_id'], ['ticket.id'], name=op.f('fk_service_claim_ticket_id_ticket')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_service_claim')),
    sa.UniqueConstraint('number', name=op.f('uq_service_claim_number'))
    )
    with op.batch_alter_table('service_claim', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_service_claim_asset_id'), ['asset_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_service_claim_contract_id'), ['contract_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_service_claim_status'), ['status'], unique=False)
        batch_op.create_index(batch_op.f('ix_service_claim_supplier_id'), ['supplier_id'], unique=False)


def downgrade():
    op.drop_table('service_claim')
    op.drop_table('swap')
