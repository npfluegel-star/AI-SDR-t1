"""checkpoint 6: step variants, message variant attribution, reply sentiment

Revision ID: 0004
Revises: 0003
Create Date: 2026-06-09

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'step_variants',
        sa.Column('step_id', sa.UUID(), nullable=False),
        sa.Column('variant_index', sa.Integer(), nullable=False),
        sa.Column('subject_template', sa.Text(), nullable=False),
        sa.Column('body_template', sa.Text(), nullable=False),
        sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('id', sa.UUID(), server_default=sa.text('gen_random_uuid()'), nullable=False),
        sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('tenant_id', sa.UUID(), nullable=True),
        sa.ForeignKeyConstraint(['step_id'], ['sequence_steps.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('step_id', 'variant_index'),
    )
    op.add_column('messages', sa.Column('variant_id', sa.UUID(), nullable=True))
    op.add_column('messages', sa.Column('sentiment', sa.Text(), nullable=True))
    op.create_foreign_key(
        'fk_messages_variant_id', 'messages', 'step_variants', ['variant_id'], ['id']
    )


def downgrade() -> None:
    op.drop_constraint('fk_messages_variant_id', 'messages', type_='foreignkey')
    op.drop_column('messages', 'sentiment')
    op.drop_column('messages', 'variant_id')
    op.drop_table('step_variants')
