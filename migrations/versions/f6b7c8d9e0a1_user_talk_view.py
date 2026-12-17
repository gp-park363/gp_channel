"""user talk view

Revision ID: f6b7c8d9e0a1
Revises: e5a6b7c8d9f0
Create Date: 2026-12-17 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f6b7c8d9e0a1'
down_revision: Union[str, Sequence[str], None] = 'e5a6b7c8d9f0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """소통 채널을 보는 방식(기본·리스트). 비어 있으면 기본(글 카드)이다."""
    op.add_column('user', sa.Column('talk_view', sa.String(length=10), nullable=True))


def downgrade() -> None:
    op.drop_column('user', 'talk_view')
