"""edoc previous

Revision ID: c3e4f5a6b7d8
Revises: b2d3e4f5a6c7
Create Date: 2026-12-10 13:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'c3e4f5a6b7d8'
down_revision: Union[str, Sequence[str], None] = 'b2d3e4f5a6c7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """전자결재 3단계(edoc_channel.md 6절). 연계 결재의 앞 문서를 적는다."""
    op.add_column('edoc', sa.Column('previous_post_id', sa.Integer(), nullable=True))
    op.create_foreign_key(op.f('fk_edoc_previous_post_id_post'), 'edoc', 'post', ['previous_post_id'], ['id'])
    op.create_index(op.f('ix_edoc_previous_post_id'), 'edoc', ['previous_post_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_edoc_previous_post_id'), table_name='edoc')
    op.drop_constraint(op.f('fk_edoc_previous_post_id_post'), 'edoc', type_='foreignkey')
    op.drop_column('edoc', 'previous_post_id')
