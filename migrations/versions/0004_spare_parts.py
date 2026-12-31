"""EAMS FRS slice 2: spare parts, stock points, lots, ledger, reservations (FR-6.1 - FR-6.3)

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-31

"""
from alembic import op
import sqlalchemy as sa


revision = '0004'
down_revision = '0003'
branch_labels = None
depends_on = None

QTY = sa.Numeric(precision=14, scale=3)
MONEY = sa.Numeric(precision=14, scale=2)
RATE = sa.Numeric(precision=14, scale=4)


def _ts():
    return [sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False)]


def upgrade():
    op.create_table('stock_point',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=120), nullable=False),
    sa.Column('code', sa.String(length=20), nullable=True),
    sa.Column('location_id', sa.Integer(), nullable=True),
    sa.Column('department_id', sa.Integer(), nullable=True),
    sa.Column('markup_percent', sa.Numeric(precision=6, scale=2), nullable=False),
    sa.Column('active', sa.Boolean(), nullable=False),
    *_ts(),
    sa.ForeignKeyConstraint(['location_id'], ['location.id'], name=op.f('fk_stock_point_location_id_location')),
    sa.ForeignKeyConstraint(['department_id'], ['department.id'], name=op.f('fk_stock_point_department_id_department')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_stock_point'))
    )
    with op.batch_alter_table('stock_point', schema=None) as batch_op:
        batch_op.create_index('uq_stock_point_name_ci', [sa.text('lower(name)')], unique=True)

    op.create_table('part',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=40), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('unit', sa.String(length=20), nullable=False),
    sa.Column('part_group', sa.String(length=60), nullable=True),
    sa.Column('make_id', sa.Integer(), nullable=True),
    sa.Column('is_consumable', sa.Boolean(), nullable=False),
    sa.Column('tracks_batch', sa.Boolean(), nullable=False),
    sa.Column('tracks_expiry', sa.Boolean(), nullable=False),
    sa.Column('standard_cost', RATE, nullable=True),
    sa.Column('mrp', MONEY, nullable=True),
    sa.Column('active', sa.Boolean(), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    *_ts(),
    sa.ForeignKeyConstraint(['make_id'], ['make.id'], name=op.f('fk_part_make_id_make')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_part'))
    )
    with op.batch_alter_table('part', schema=None) as batch_op:
        batch_op.create_index('uq_part_code_ci', [sa.text('lower(code)')], unique=True)
        batch_op.create_index('ix_part_name_ci', [sa.text('lower(name)')], unique=False)

    op.create_table('stock_level',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('part_id', sa.Integer(), nullable=False),
    sa.Column('stock_point_id', sa.Integer(), nullable=False),
    sa.Column('bin', sa.String(length=40), nullable=True),
    sa.Column('min_qty', QTY, nullable=False),
    sa.Column('reorder_qty', QTY, nullable=False),
    sa.Column('max_qty', QTY, nullable=True),
    sa.ForeignKeyConstraint(['part_id'], ['part.id'], name=op.f('fk_stock_level_part_id_part')),
    sa.ForeignKeyConstraint(['stock_point_id'], ['stock_point.id'], name=op.f('fk_stock_level_stock_point_id_stock_point')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_stock_level'))
    )
    with op.batch_alter_table('stock_level', schema=None) as batch_op:
        batch_op.create_index('uq_stock_level', ['part_id', 'stock_point_id'], unique=True)

    op.create_table('stock_lot',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('part_id', sa.Integer(), nullable=False),
    sa.Column('stock_point_id', sa.Integer(), nullable=False),
    sa.Column('batch_no', sa.String(length=60), nullable=True),
    sa.Column('expiry_date', sa.Date(), nullable=True),
    sa.Column('qty', QTY, nullable=False),
    sa.Column('unit_cost', RATE, nullable=False),
    sa.Column('received_on', sa.Date(), nullable=True),
    sa.Column('version', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['part_id'], ['part.id'], name=op.f('fk_stock_lot_part_id_part')),
    sa.ForeignKeyConstraint(['stock_point_id'], ['stock_point.id'], name=op.f('fk_stock_lot_stock_point_id_stock_point')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_stock_lot'))
    )
    with op.batch_alter_table('stock_lot', schema=None) as batch_op:
        batch_op.create_index('ix_stock_lot_part_point', ['part_id', 'stock_point_id'], unique=False)
        batch_op.create_index('ix_stock_lot_expiry', ['expiry_date'], unique=False)

    op.create_table('stock_move',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('part_id', sa.Integer(), nullable=False),
    sa.Column('stock_point_id', sa.Integer(), nullable=False),
    sa.Column('lot_id', sa.Integer(), nullable=True),
    sa.Column('qty', QTY, nullable=False),
    sa.Column('unit_cost', RATE, nullable=False),
    sa.Column('value', MONEY, nullable=False),
    sa.Column('asset_id', sa.Integer(), nullable=True),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('work_order_id', sa.Integer(), nullable=True),
    sa.Column('grn_line_id', sa.Integer(), nullable=True),
    sa.Column('returns_move_id', sa.Integer(), nullable=True),
    sa.Column('charge_department_id', sa.Integer(), nullable=True),
    sa.Column('charge_amount', MONEY, nullable=True),
    sa.Column('user_id', sa.Integer(), nullable=True),
    sa.Column('note', sa.Text(), nullable=True),
    sa.ForeignKeyConstraint(['part_id'], ['part.id'], name=op.f('fk_stock_move_part_id_part')),
    sa.ForeignKeyConstraint(['stock_point_id'], ['stock_point.id'], name=op.f('fk_stock_move_stock_point_id_stock_point')),
    sa.ForeignKeyConstraint(['lot_id'], ['stock_lot.id'], name=op.f('fk_stock_move_lot_id_stock_lot')),
    sa.ForeignKeyConstraint(['asset_id'], ['asset.id'], name=op.f('fk_stock_move_asset_id_asset')),
    sa.ForeignKeyConstraint(['ticket_id'], ['ticket.id'], name=op.f('fk_stock_move_ticket_id_ticket')),
    sa.ForeignKeyConstraint(['work_order_id'], ['work_order.id'], name=op.f('fk_stock_move_work_order_id_work_order')),
    sa.ForeignKeyConstraint(['grn_line_id'], ['grn_line.id'], name=op.f('fk_stock_move_grn_line_id_grn_line')),
    sa.ForeignKeyConstraint(['returns_move_id'], ['stock_move.id'], name=op.f('fk_stock_move_returns_move_id_stock_move')),
    sa.ForeignKeyConstraint(['charge_department_id'], ['department.id'], name=op.f('fk_stock_move_charge_department_id_department')),
    sa.ForeignKeyConstraint(['user_id'], ['app_user.id'], name=op.f('fk_stock_move_user_id_app_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_stock_move'))
    )
    with op.batch_alter_table('stock_move', schema=None) as batch_op:
        batch_op.create_index('ix_stock_move_part_at', ['part_id', 'at'], unique=False)
        batch_op.create_index('ix_stock_move_asset', ['asset_id'], unique=False)
        batch_op.create_index('ix_stock_move_ticket', ['ticket_id'], unique=False)
        batch_op.create_index('ix_stock_move_work_order', ['work_order_id'], unique=False)
        batch_op.create_index('ix_stock_move_returns', ['returns_move_id'], unique=False)

    op.create_table('reservation',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('part_id', sa.Integer(), nullable=False),
    sa.Column('stock_point_id', sa.Integer(), nullable=False),
    sa.Column('qty', QTY, nullable=False),
    sa.Column('issued_qty', QTY, nullable=False),
    sa.Column('ticket_id', sa.Integer(), nullable=True),
    sa.Column('work_order_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=12), nullable=False),
    sa.Column('created_by_id', sa.Integer(), nullable=True),
    *_ts(),
    sa.ForeignKeyConstraint(['part_id'], ['part.id'], name=op.f('fk_reservation_part_id_part')),
    sa.ForeignKeyConstraint(['stock_point_id'], ['stock_point.id'], name=op.f('fk_reservation_stock_point_id_stock_point')),
    sa.ForeignKeyConstraint(['ticket_id'], ['ticket.id'], name=op.f('fk_reservation_ticket_id_ticket')),
    sa.ForeignKeyConstraint(['work_order_id'], ['work_order.id'], name=op.f('fk_reservation_work_order_id_work_order')),
    sa.ForeignKeyConstraint(['created_by_id'], ['app_user.id'], name=op.f('fk_reservation_created_by_id_app_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_reservation'))
    )
    with op.batch_alter_table('reservation', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_reservation_status'), ['status'], unique=False)
        batch_op.create_index('ix_reservation_part_point', ['part_id', 'stock_point_id'], unique=False)

    with op.batch_alter_table('grn', schema=None) as batch_op:
        batch_op.add_column(sa.Column('stock_point_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_grn_stock_point_id_stock_point'), 'stock_point', ['stock_point_id'], ['id'])
    with op.batch_alter_table('grn_line', schema=None) as batch_op:
        batch_op.add_column(sa.Column('part_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('batch_no', sa.String(length=60), nullable=True))
        batch_op.add_column(sa.Column('expiry_date', sa.Date(), nullable=True))
        batch_op.create_foreign_key(batch_op.f('fk_grn_line_part_id_part'), 'part', ['part_id'], ['id'])

    # The stock ledger is append-only, like the audit trail.
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("""
            CREATE OR REPLACE FUNCTION stock_move_immutable() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'stock_move is append-only'; END; $$ LANGUAGE plpgsql;
            CREATE TRIGGER stock_move_no_change BEFORE UPDATE OR DELETE ON stock_move
            FOR EACH ROW EXECUTE FUNCTION stock_move_immutable();
        """)


def downgrade():
    if op.get_bind().dialect.name == 'postgresql':
        op.execute("DROP TRIGGER IF EXISTS stock_move_no_change ON stock_move; DROP FUNCTION IF EXISTS stock_move_immutable();")
    with op.batch_alter_table('grn_line', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_grn_line_part_id_part'), type_='foreignkey')
        batch_op.drop_column('expiry_date')
        batch_op.drop_column('batch_no')
        batch_op.drop_column('part_id')
    with op.batch_alter_table('grn', schema=None) as batch_op:
        batch_op.drop_constraint(batch_op.f('fk_grn_stock_point_id_stock_point'), type_='foreignkey')
        batch_op.drop_column('stock_point_id')
    for t in ('reservation', 'stock_move', 'stock_lot', 'stock_level', 'part', 'stock_point'):
        op.drop_table(t)
