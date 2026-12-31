"""EAMS FRS slice 5b: parent-child assets, BOM, document links, labour time (FR-1.3, FR-6.5)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('asset', schema=None) as batch_op:
        batch_op.add_column(sa.Column('parent_id', sa.Integer(), nullable=True))
        batch_op.create_index(batch_op.f('ix_asset_parent_id'), ['parent_id'], unique=False)
        batch_op.create_foreign_key(batch_op.f('fk_asset_parent_id_asset'), 'asset', ['parent_id'], ['id'])
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        batch_op.add_column(sa.Column('labour_minutes', sa.Integer(), nullable=True))
    with op.batch_alter_table('work_order', schema=None) as batch_op:
        batch_op.add_column(sa.Column('labour_minutes', sa.Integer(), nullable=True))

    op.create_table('bom_line',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('model_id', sa.Integer(), nullable=True),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('part_id', sa.Integer(), nullable=False),
    sa.Column('qty', sa.Numeric(precision=12, scale=3), nullable=False),
    sa.Column('note', sa.String(length=200), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_bom_line_asset_id_asset')),
    sa.ForeignKeyConstraint(['model_id'], ['asset_model.id'], name=op.f('fk_bom_line_model_id_asset_model')),
    sa.ForeignKeyConstraint(['part_id'], ['part.id'], name=op.f('fk_bom_line_part_id_part')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_bom_line'))
    )
    with op.batch_alter_table('bom_line', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_bom_line_asset_id'), ['asset_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_bom_line_model_id'), ['model_id'], unique=False)

    op.create_table('document_link',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('model_id', sa.Integer(), nullable=True),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('kind', sa.String(length=15), nullable=False),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('url', sa.String(length=500), nullable=False),
    sa.Column('revision', sa.String(length=30), nullable=True),
    sa.Column('superseded_by_id', sa.Integer(), nullable=True),
    sa.Column('added_by_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['added_by_id'], ['app_user.id'], name=op.f('fk_document_link_added_by_id_app_user')),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_document_link_asset_id_asset')),
    sa.ForeignKeyConstraint(['model_id'], ['asset_model.id'], name=op.f('fk_document_link_model_id_asset_model')),
    sa.ForeignKeyConstraint(['superseded_by_id'], ['document_link.id'], name=op.f('fk_document_link_superseded_by_id_document_link')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_document_link'))
    )
    with op.batch_alter_table('document_link', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_document_link_asset_id'), ['asset_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_document_link_model_id'), ['model_id'], unique=False)


def downgrade():
    op.drop_table('document_link')
    op.drop_table('bom_line')
    with op.batch_alter_table('work_order', schema=None) as batch_op:
        batch_op.drop_column('labour_minutes')
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        batch_op.drop_column('labour_minutes')
    with op.batch_alter_table('asset', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_asset_parent_id_asset'), type_='foreignkey')
        batch_op.drop_index(batch_op.f('ix_asset_parent_id'))
        batch_op.drop_column('parent_id')
