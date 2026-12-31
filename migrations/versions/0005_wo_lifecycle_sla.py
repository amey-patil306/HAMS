"""EAMS FRS slice 3: work-order lifecycle, sign-offs, SLA, failure codes, RCA, skills
(FR-4.3, 4.4, 4.5, 7.1, 7.3; 9.1 skill matrix)

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0005'
down_revision = '0004'
branch_labels = None
depends_on = None

TICKET_FKS = [("approved_by_id", "app_user"), ("qa_by_id", "app_user"), ("closed_by_id", "app_user"),
              ("symptom_id", "failure_code"), ("failure_mode_id", "failure_code"), ("cause_id", "failure_code"),
              ("remedy_id", "failure_code")]


def upgrade():
    op.create_table('failure_code',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=15), nullable=False),
    sa.Column('code', sa.String(length=20), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('asset_class', sa.String(length=20), nullable=True),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('merged_into_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_failure_code'))
    )
    with op.batch_alter_table('failure_code', schema=None) as batch_op:
        batch_op.create_index('uq_failure_code_kind_code_ci', ['kind', sa.text('lower(code)')], unique=True)

    op.create_table('signoff',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('entity_type', sa.String(length=20), nullable=False),
    sa.Column('entity_id', sa.Integer(), nullable=False),
    sa.Column('role', sa.String(length=20), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('signed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('statement', sa.Text(), nullable=False),
    sa.Column('ip', sa.String(length=64), nullable=True),
    sa.ForeignKeyConstraint(['user_id'], ['app_user.id'], name=op.f('fk_signoff_user_id_app_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_signoff'))
    )
    with op.batch_alter_table('signoff', schema=None) as batch_op:
        batch_op.create_index('ix_signoff_entity', ['entity_type', 'entity_id'], unique=False)

    with op.batch_alter_table('ticket', schema=None) as batch_op:
        for col, _ in TICKET_FKS:
            batch_op.add_column(sa.Column(col, sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('approved_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('qa_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('sla_tier', sa.String(length=10), nullable=True))
        batch_op.add_column(sa.Column('response_due_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('resolve_due_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('paused_minutes', sa.Integer(), nullable=False, server_default='0'))
        batch_op.add_column(sa.Column('escalation_level', sa.Integer(), nullable=False, server_default='0'))
        batch_op.add_column(sa.Column('escalated_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('five_whys', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('fishbone', sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column('capa_reference', sa.String(length=100), nullable=True))
        for col, ref in TICKET_FKS:
            batch_op.create_foreign_key(batch_op.f(f'fk_ticket_{col}_{ref}'), ref, [col], ['id'])

    with op.batch_alter_table('app_user', schema=None) as batch_op:
        batch_op.add_column(sa.Column('skills', sa.JSON(), nullable=True))
    with op.batch_alter_table('category', schema=None) as batch_op:
        batch_op.add_column(sa.Column('required_skills', sa.JSON(), nullable=True))

    # Tickets raised before the approval step existed count as approved when raised.
    op.execute("UPDATE ticket SET approved_at = opened_at WHERE approved_at IS NULL")


def downgrade():
    with op.batch_alter_table('category', schema=None) as batch_op:
        batch_op.drop_column('required_skills')
    with op.batch_alter_table('app_user', schema=None) as batch_op:
        batch_op.drop_column('skills')
    with op.batch_alter_table('ticket', schema=None) as batch_op:
        for col, ref in TICKET_FKS:
            batch_op.drop_constraint(batch_op.f(f'fk_ticket_{col}_{ref}'), type_='foreignkey')
        for col in ['capa_reference', 'fishbone', 'five_whys', 'escalated_at', 'escalation_level', 'paused_minutes',
                    'resolve_due_at', 'response_due_at', 'sla_tier', 'qa_at', 'approved_at'] + [c for c, _ in TICKET_FKS]:
            batch_op.drop_column(col)
    op.drop_table('signoff')
    op.drop_table('failure_code')
