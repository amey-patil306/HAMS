"""EAMS FRS slice 1: GRN onboarding, CWIP and commissioning (FR-2.1 - FR-2.3)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0003'
down_revision = '0002'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('grn',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('number', sa.String(length=20), nullable=False),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('supplier_id', sa.Integer(), nullable=False),
    sa.Column('grn_date', sa.Date(), nullable=False),
    sa.Column('po_number', sa.String(length=60), nullable=True),
    sa.Column('invoice_number', sa.String(length=60), nullable=True),
    sa.Column('invoice_date', sa.Date(), nullable=True),
    sa.Column('tax_mode', sa.String(length=10), nullable=False),
    sa.Column('itc_claimable', sa.Boolean(), nullable=False),
    sa.Column('freight', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('installation', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('invoice_total', sa.Numeric(precision=14, scale=2), nullable=True),
    sa.Column('department_id', sa.Integer(), nullable=True),
    sa.Column('location_id', sa.Integer(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_by_id', sa.Integer(), nullable=True),
    sa.Column('posted_by_id', sa.Integer(), nullable=True),
    sa.Column('posted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['supplier_id'], ['supplier.id'], name=op.f('fk_grn_supplier_id_supplier')),
    sa.ForeignKeyConstraint(['department_id'], ['department.id'], name=op.f('fk_grn_department_id_department')),
    sa.ForeignKeyConstraint(['location_id'], ['location.id'], name=op.f('fk_grn_location_id_location')),
    sa.ForeignKeyConstraint(['created_by_id'], ['app_user.id'], name=op.f('fk_grn_created_by_id_app_user')),
    sa.ForeignKeyConstraint(['posted_by_id'], ['app_user.id'], name=op.f('fk_grn_posted_by_id_app_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_grn')),
    sa.UniqueConstraint('number', name=op.f('uq_grn_number'))
    )
    with op.batch_alter_table('grn', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_grn_status'), ['status'], unique=False)

    op.create_table('grn_line',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('grn_id', sa.Integer(), nullable=False),
    sa.Column('line_no', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=12), nullable=False),
    sa.Column('description', sa.String(length=200), nullable=False),
    sa.Column('category_id', sa.Integer(), nullable=True),
    sa.Column('sub_category_id', sa.Integer(), nullable=True),
    sa.Column('make_id', sa.Integer(), nullable=True),
    sa.Column('model_id', sa.Integer(), nullable=True),
    sa.Column('quantity', sa.Integer(), nullable=False),
    sa.Column('unit_price', sa.Numeric(precision=14, scale=2), nullable=False),
    sa.Column('tax_percent', sa.Numeric(precision=5, scale=2), nullable=False),
    sa.Column('warranty_months', sa.Integer(), nullable=True),
    sa.Column('serials', sa.JSON(), nullable=True),
    sa.ForeignKeyConstraint(['grn_id'], ['grn.id'], name=op.f('fk_grn_line_grn_id_grn'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['category_id'], ['category.id'], name=op.f('fk_grn_line_category_id_category')),
    sa.ForeignKeyConstraint(['sub_category_id'], ['category.id'], name=op.f('fk_grn_line_sub_category_id_category')),
    sa.ForeignKeyConstraint(['make_id'], ['make.id'], name=op.f('fk_grn_line_make_id_make')),
    sa.ForeignKeyConstraint(['model_id'], ['asset_model.id'], name=op.f('fk_grn_line_model_id_asset_model')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_grn_line'))
    )
    with op.batch_alter_table('grn_line', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_grn_line_grn_id'), ['grn_id'], unique=False)

    op.create_table('commissioning',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=False),
    sa.Column('commissioned_on', sa.Date(), nullable=False),
    sa.Column('results', sa.JSON(), nullable=False),
    sa.Column('baseline_readings', sa.Text(), nullable=False),
    sa.Column('no_warranty_reason', sa.Text(), nullable=True),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('outcome', sa.String(length=10), nullable=False),
    sa.Column('performed_by_id', sa.Integer(), nullable=False),
    sa.Column('performed_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_commissioning_asset_id_asset')),
    sa.ForeignKeyConstraint(['performed_by_id'], ['app_user.id'], name=op.f('fk_commissioning_performed_by_id_app_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_commissioning'))
    )
    with op.batch_alter_table('commissioning', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_commissioning_asset_id'), ['asset_id'], unique=False)
        batch_op.create_index('ix_commissioning_asset_at', ['asset_id', 'performed_at'], unique=False)

    with op.batch_alter_table('asset', schema=None) as batch_op:
        batch_op.add_column(sa.Column('grn_line_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('capitalised_on', sa.Date(), nullable=True))
        batch_op.create_index(batch_op.f('ix_asset_grn_line_id'), ['grn_line_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_asset_grn_line_id_grn_line'), 'grn_line', ['grn_line_id'], ['id'])


def downgrade():
    with op.batch_alter_table('asset', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_asset_grn_line_id_grn_line'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_asset_grn_line_id'))
        batch_op.drop_column('capitalised_on')
        batch_op.drop_column('grn_line_id')
    with op.batch_alter_table('commissioning', schema=None) as batch_op:
        batch_op.drop_index('ix_commissioning_asset_at')
        batch_op.drop_index(batch_op.f('ix_commissioning_asset_id'))
    op.drop_table('commissioning')
    with op.batch_alter_table('grn_line', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_grn_line_grn_id'))
    op.drop_table('grn_line')
    with op.batch_alter_table('grn', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_grn_status'))
    op.drop_table('grn')
