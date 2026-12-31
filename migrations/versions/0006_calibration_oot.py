"""EAMS FRS slice 4: calibration control, QA hold, out-of-tolerance investigations (FR-5.1, FR-5.2)

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0006'
down_revision = '0005'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('category', schema=None) as batch_op:
        batch_op.add_column(sa.Column('safety_critical', sa.Boolean(), nullable=False, server_default=sa.text('false')))
    with op.batch_alter_table('maintenance_plan', schema=None) as batch_op:
        batch_op.add_column(sa.Column('measurements', sa.JSON(), nullable=True))
    with op.batch_alter_table('work_order', schema=None) as batch_op:
        batch_op.add_column(sa.Column('readings', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('out_of_tolerance', sa.Boolean(), nullable=False, server_default=sa.text('false')))
        batch_op.add_column(sa.Column('reference_asset_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('reference_standard', sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column('reference_cert_no', sa.String(length=100), nullable=True))
        batch_op.add_column(sa.Column('reference_cert_expiry', sa.Date(), nullable=True))
        batch_op.add_column(sa.Column('certificate_expires_on', sa.Date(), nullable=True))
        batch_op.create_index(batch_op.f('ix_work_order_reference_asset_id'), ['reference_asset_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_work_order_reference_asset_id_asset'), 'asset',
                                    ['reference_asset_id'], ['id'])

    op.create_table('oot_investigation',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('work_order_id', sa.Integer(), nullable=True),
    sa.Column('detected_on', sa.Date(), nullable=False),
    sa.Column('last_pass_on', sa.Date(), nullable=True),
    sa.Column('findings', sa.Text(), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('conclusion', sa.Text(), nullable=True),
    sa.Column('incident_id', sa.Integer(), nullable=True),
    sa.Column('closed_by_id', sa.Integer(), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_oot_investigation_asset_id_asset')),
    sa.ForeignKeyConstraint(['closed_by_id'], ['app_user.id'], name=op.f('fk_oot_investigation_closed_by_id_app_user')),
    sa.ForeignKeyConstraint(['incident_id'], ['incident.id'], name=op.f('fk_oot_investigation_incident_id_incident')),
    sa.ForeignKeyConstraint(['work_order_id'], ['work_order.id'], name=op.f('fk_oot_investigation_work_order_id_work_order')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_oot_investigation')),
    sa.UniqueConstraint('number', name=op.f('uq_oot_investigation_number'))
    )
    with op.batch_alter_table('oot_investigation', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_oot_investigation_asset_id'), ['asset_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_oot_investigation_status'), ['status'], unique=False)

    op.create_table('oot_impact',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('investigation_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=15), nullable=False),
    sa.Column('work_order_id', sa.Integer(), nullable=True),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('reference', sa.String(length=100), nullable=True),
    sa.Column('description', sa.Text(), nullable=False),
    sa.Column('decision', sa.String(length=12), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('decided_by_id', sa.Integer(), nullable=True),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_oot_impact_asset_id_asset')),
    sa.ForeignKeyConstraint(['decided_by_id'], ['app_user.id'], name=op.f('fk_oot_impact_decided_by_id_app_user')),
    sa.ForeignKeyConstraint(['investigation_id'], ['oot_investigation.id'], name=op.f('fk_oot_impact_investigation_id_oot_investigation'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['work_order_id'], ['work_order.id'], name=op.f('fk_oot_impact_work_order_id_work_order')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_oot_impact'))
    )
    with op.batch_alter_table('oot_impact', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_oot_impact_investigation_id'), ['investigation_id'], unique=False)


def downgrade():
    op.drop_table('oot_impact')
    op.drop_table('oot_investigation')
    with op.batch_alter_table('work_order', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_work_order_reference_asset_id_asset'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_work_order_reference_asset_id'))
        for col in ('certificate_expires_on', 'reference_cert_expiry', 'reference_cert_no', 'reference_standard',
                    'reference_asset_id', 'out_of_tolerance', 'readings'):
            batch_op.drop_column(col)
    with op.batch_alter_table('maintenance_plan', schema=None) as batch_op:
        batch_op.drop_column('measurements')
    with op.batch_alter_table('category', schema=None) as batch_op:
        batch_op.drop_column('safety_critical')
