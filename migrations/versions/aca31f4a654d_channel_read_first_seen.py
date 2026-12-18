"""channel read first seen

Revision ID: aca31f4a654d
Revises: f6b7c8d9e0a1
Create Date: 2026-12-18 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'aca31f4a654d'
down_revision: Union[str, Sequence[str], None] = 'f6b7c8d9e0a1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """채널을 처음 볼 때의 마지막 글 번호(답글 포함). 이미 있는 행은 0으로 두어 지금 기준을 그대로 쓴다."""
    op.add_column(
        'channel_read',
        sa.Column('first_seen_post_id', sa.Integer(), server_default=sa.text('0'), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('channel_read', 'first_seen_post_id')
