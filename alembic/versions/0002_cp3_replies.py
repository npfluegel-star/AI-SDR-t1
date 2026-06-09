"""checkpoint 3: suppressions table, cancelled task status

Revision ID: 0002
Revises: 0001
Create Date: 2026-06-09

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'suppressions',
        sa.Column('email', postgresql.CITEXT(), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('source', sa.Text(), nullable=True),
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('tenant_id', sa.UUID(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email'),
    )
    op.drop_constraint('ck_status_valid', 'tasks', type_='check')
    op.create_check_constraint(
        'ck_status_valid',
        'tasks',
        "status IN ('pending', 'running', 'done', 'failed', 'dead', 'cancelled')",
    )


def downgrade() -> None:
    op.drop_constraint('ck_status_valid', 'tasks', type_='check')
    op.create_check_constraint(
        'ck_status_valid',
        'tasks',
        "status IN ('pending', 'running', 'done', 'failed', 'dead')",
    )
    op.drop_table('suppressions')
