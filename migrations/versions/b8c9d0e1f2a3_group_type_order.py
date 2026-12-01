"""group channel type order

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-01 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'b8c9d0e1f2a3'
down_revision: Union[str, Sequence[str], None] = 'a7b8c9d0e1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """그룹 안의 채널 유형 순서. 비어 있으면 기본 순서라서 기존 화면은 그대로다."""
    op.add_column(
        'workspace_group',
        sa.Column('type_order', postgresql.ARRAY(sa.String(length=20)), nullable=True),
    )


def downgrade() -> None:
    op.drop_column('workspace_group', 'type_order')
