"""thread read

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-02 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c9d0e1f2a3b4'
down_revision: Union[str, Sequence[str], None] = 'b8c9d0e1f2a3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """할 일 쓰레드의 읽은 위치. 지금까지의 답글은 모두 본 것으로 치도록 기준 번호를 남긴다."""
    op.create_table(
        'app_state',
        sa.Column('key', sa.String(length=50), nullable=False),
        sa.Column('value', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('key'),
    )
    op.create_table(
        'thread_read',
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('last_reply_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['post_id'], ['post.id']),
        sa.ForeignKeyConstraint(['user_id'], ['user.id']),
        sa.PrimaryKeyConstraint('user_id', 'post_id'),
    )
    op.execute(
        "insert into app_state (key, value) "
        "select 'thread_read_baseline', coalesce(max(id), 0) from post"
    )


def downgrade() -> None:
    op.drop_table('thread_read')
    op.drop_table('app_state')
