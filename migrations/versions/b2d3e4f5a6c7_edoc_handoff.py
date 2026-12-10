"""edoc handoff

Revision ID: b2d3e4f5a6c7
Revises: a1c2e3d4f5b6
Create Date: 2026-12-10 11:10:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'b2d3e4f5a6c7'
down_revision: Union[str, Sequence[str], None] = 'a1c2e3d4f5b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """전자결재 2단계(edoc_channel.md 6절). 승인된 문서를 다른 부서에 전달한다."""
    op.create_table('edoc_handoff',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=10), nullable=False),
    sa.Column('department_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('assignee_id', sa.Integer(), nullable=True),
    sa.Column('comment', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('accepted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_by', sa.Integer(), nullable=True),
    sa.Column('seen_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("kind IN ('receive', 'next')", name=op.f('ck_edoc_handoff_kind')),
    sa.CheckConstraint("status IN ('waiting', 'processing', 'done', 'returned', 'ended')", name=op.f('ck_edoc_handoff_status')),
    sa.ForeignKeyConstraint(['assignee_id'], ['user.id'], name=op.f('fk_edoc_handoff_assignee_id_user')),
    sa.ForeignKeyConstraint(['closed_by'], ['user.id'], name=op.f('fk_edoc_handoff_closed_by_user')),
    sa.ForeignKeyConstraint(['department_id'], ['department.id'], name=op.f('fk_edoc_handoff_department_id_department')),
    sa.ForeignKeyConstraint(['post_id'], ['edoc.post_id'], name=op.f('fk_edoc_handoff_post_id_edoc')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_edoc_handoff'))
    )
    op.create_index(op.f('ix_edoc_handoff_post_id'), 'edoc_handoff', ['post_id'], unique=False)
    op.create_index(op.f('ix_edoc_handoff_assignee_id'), 'edoc_handoff', ['assignee_id'], unique=False)
    op.create_index('ix_edoc_handoff_open', 'edoc_handoff', ['post_id'], unique=True, postgresql_where=sa.text("status IN ('waiting', 'processing')"))
    op.create_table('edoc_handoff_target',
    sa.Column('handoff_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['handoff_id'], ['edoc_handoff.id'], name=op.f('fk_edoc_handoff_target_handoff_id_edoc_handoff')),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_edoc_handoff_target_user_id_user')),
    sa.PrimaryKeyConstraint('handoff_id', 'user_id', name=op.f('pk_edoc_handoff_target'))
    )
    op.create_index(op.f('ix_edoc_handoff_target_user_id'), 'edoc_handoff_target', ['user_id'], unique=False)


def downgrade() -> None:
    op.drop_table('edoc_handoff_target')
    op.drop_table('edoc_handoff')
