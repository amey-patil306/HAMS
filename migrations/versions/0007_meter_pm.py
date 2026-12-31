"""EAMS FRS slice 5a: meter-based and whichever-first PM, meter readings (FR-4.1)

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('meter_reading',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('meter', sa.String(length=20), nullable=False),
    sa.Column('value', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('source', sa.String(length=15), nullable=False),
    sa.Column('reset', sa.Boolean(), nullable=False, server_default=sa.text('false')),
    sa.Column('note', sa.String(length=300), nullable=True),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('work_order_id', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_meter_reading_asset_id_asset')),
    sa.ForeignKeyConstraint(['user_id'], ['app_user.id'], name=op.f('fk_meter_reading_user_id_app_user')),
    sa.ForeignKeyConstraint(['work_order_id'], ['work_order.id'], name=op.f('fk_meter_reading_work_order_id_work_order')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_meter_reading'))
    )
    with op.batch_alter_table('meter_reading', schema=None) as batch_op:
        batch_op.create_index('ix_meter_reading_asset_meter', ['asset_id', 'meter', 'read_at'], unique=False)

    with op.batch_alter_table('maintenance_plan', schema=None) as batch_op:
        batch_op.alter_column('frequency_value', existing_type=sa.Integer(), nullable=True)
        batch_op.add_column(sa.Column('trigger', sa.String(length=10), nullable=False, server_default='calendar'))
        batch_op.add_column(sa.Column('meter', sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column('meter_interval', sa.Numeric(precision=14, scale=2), nullable=True))
    with op.batch_alter_table('work_order', schema=None) as batch_op:
        batch_op.add_column(sa.Column('due_meter', sa.Numeric(precision=14, scale=2), nullable=True))
        batch_op.add_column(sa.Column('meter_at_completion', sa.Numeric(precision=14, scale=2), nullable=True))
        batch_op.add_column(sa.Column('due_reason', sa.String(length=10), nullable=True))


def downgrade():
    with op.batch_alter_table('work_order', schema=None) as batch_op:
        batch_op.drop_column('due_reason')
        batch_op.drop_column('meter_at_completion')
        batch_op.drop_column('due_meter')
    with op.batch_alter_table('maintenance_plan', schema=None) as batch_op:
        batch_op.drop_column('meter_interval')
        batch_op.drop_column('meter')
        batch_op.drop_column('trigger')
        batch_op.alter_column('frequency_value', existing_type=sa.Integer(), nullable=False)
    op.drop_table('meter_reading')
