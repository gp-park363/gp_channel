"""attachment versions

Revision ID: c4d1e7a2b9f0
Revises: b36cf2ed37bf
Create Date: 2026-11-30 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4d1e7a2b9f0'
down_revision: Union[str, Sequence[str], None] = 'b36cf2ed37bf'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """문서 파일을 바꿔도 버전별로 남긴다. 지금까지의 파일은 버전 1부터 계속 붙어 있었다."""
    op.add_column(
        'attachment',
        sa.Column('added_version', sa.Integer(), server_default='1', nullable=False),
    )
    op.add_column('attachment', sa.Column('removed_version', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('attachment', 'removed_version')
    op.drop_column('attachment', 'added_version')
