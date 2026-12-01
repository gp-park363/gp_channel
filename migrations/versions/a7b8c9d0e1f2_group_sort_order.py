"""group sort order

Revision ID: a7b8c9d0e1f2
Revises: f5a6b7c8d9e0
Create Date: 2026-12-01 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a7b8c9d0e1f2'
down_revision: Union[str, Sequence[str], None] = 'f5a6b7c8d9e0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """그룹 표시 순서. 기존 그룹은 지금 보이는 이름순대로 번호를 매긴다."""
    op.add_column(
        'workspace_group',
        sa.Column('sort_order', sa.Integer(), server_default='0', nullable=False),
    )
    op.execute(
        """
        UPDATE workspace_group AS g SET sort_order = o.position
        FROM (
            SELECT id, ROW_NUMBER() OVER (ORDER BY name, id) AS position
            FROM workspace_group
        ) AS o
        WHERE g.id = o.id
        """
    )


def downgrade() -> None:
    op.drop_column('workspace_group', 'sort_order')
