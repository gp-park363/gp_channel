"""attachment created_at

Revision ID: d8a3f5c6e1b2
Revises: c4d1e7a2b9f0
Create Date: 2026-11-30 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd8a3f5c6e1b2'
down_revision: Union[str, Sequence[str], None] = 'c4d1e7a2b9f0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """파일 등록 시각. 지금까지 첨부는 글을 쓸 때만 붙었으므로 글을 쓴 시각으로 채운다."""
    op.add_column(
        'attachment',
        sa.Column(
            'created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False
        ),
    )
    op.execute(
        "UPDATE attachment SET created_at = post.created_at FROM post WHERE post.id = attachment.post_id"
    )


def downgrade() -> None:
    op.drop_column('attachment', 'created_at')
