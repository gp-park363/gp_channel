"""suggest

Revision ID: f5a6b7c8d9e0
Revises: e1f2a3b4c5d6
Create Date: 2026-12-01 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f5a6b7c8d9e0'
down_revision: Union[str, Sequence[str], None] = 'e1f2a3b4c5d6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TYPES = "'talk', 'vote', 'doc', 'approval', 'work', 'flow', 'task', 'mail'"


def upgrade() -> None:
    """시스템 건의(suggest_channel.md). 건의 그룹과 채널은 처음 건의를 올릴 때 만든다."""
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(op.f("ck_channel_type"), "channel", f"type IN ({TYPES}, 'suggest')")
    op.create_table(
        'suggestion',
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=10), nullable=False),
        sa.Column('result', sa.String(length=10), nullable=True),
        sa.Column('result_note', sa.String(length=500), nullable=True),
        sa.Column('done_from', sa.String(length=10), nullable=True),
        sa.Column('status_changed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('status_changed_by', sa.Integer(), nullable=True),
        sa.CheckConstraint("status IN ('registered', 'accepted', 'confirmed', 'done')", name=op.f('ck_suggestion_status')),
        sa.CheckConstraint("result IS NULL OR result IN ('explain', 'improve', 'separate', 'duplicate', 'other')", name=op.f('ck_suggestion_result')),
        sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_suggestion_post_id_post')),
        sa.ForeignKeyConstraint(['status_changed_by'], ['user.id'], name=op.f('fk_suggestion_status_changed_by_user')),
        sa.PrimaryKeyConstraint('post_id', name=op.f('pk_suggestion')),
    )
    op.create_index(op.f('ix_suggestion_status'), 'suggestion', ['status'], unique=False)
    op.create_table(
        'suggestion_member',
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(length=6), nullable=False),
        sa.Column('added_by', sa.Integer(), nullable=True),
        sa.Column('added_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("role IN ('author', 'added')", name=op.f('ck_suggestion_member_role')),
        sa.ForeignKeyConstraint(['added_by'], ['user.id'], name=op.f('fk_suggestion_member_added_by_user')),
        sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_suggestion_member_post_id_post')),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_suggestion_member_user_id_user')),
        sa.PrimaryKeyConstraint('post_id', 'user_id', name=op.f('pk_suggestion_member')),
    )
    op.create_index(op.f('ix_suggestion_member_user_id'), 'suggestion_member', ['user_id'], unique=False)
    op.create_table(
        'suggestion_read',
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('last_read_post_id', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_suggestion_read_post_id_post')),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_suggestion_read_user_id_user')),
        sa.PrimaryKeyConstraint('post_id', 'user_id', name=op.f('pk_suggestion_read')),
    )
    op.create_table(
        'suggest_manager',
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('added_by', sa.Integer(), nullable=False),
        sa.Column('added_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['added_by'], ['user.id'], name=op.f('fk_suggest_manager_added_by_user')),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_suggest_manager_user_id_user')),
        sa.PrimaryKeyConstraint('user_id', name=op.f('pk_suggest_manager')),
    )


def downgrade() -> None:
    op.drop_table('suggest_manager')
    op.drop_table('suggestion_read')
    op.drop_index(op.f('ix_suggestion_member_user_id'), table_name='suggestion_member')
    op.drop_table('suggestion_member')
    op.drop_index(op.f('ix_suggestion_status'), table_name='suggestion')
    op.drop_table('suggestion')
    # 건의 글과 건의 채널, 그 시스템 그룹을 지운다. 첨부 파일 자체는 저장소에 남는다.
    channels = "SELECT id FROM channel WHERE type = 'suggest'"
    posts = f"SELECT id FROM post WHERE channel_id IN ({channels})"
    for table in ("attachment", "post_revision", "reaction", "mention_ack"):
        op.execute(f"DELETE FROM {table} WHERE post_id IN ({posts})")
    op.execute(f"DELETE FROM post WHERE parent_post_id IN ({posts})")
    op.execute(f"DELETE FROM post WHERE id IN ({posts})")
    op.execute(f"DELETE FROM channel_read WHERE channel_id IN ({channels})")
    groups = f"SELECT group_id FROM channel WHERE type = 'suggest'"
    op.execute(f"CREATE TEMP TABLE suggest_groups AS {groups}")
    op.execute("DELETE FROM channel WHERE type = 'suggest'")
    op.execute("DELETE FROM group_manager WHERE group_id IN (SELECT group_id FROM suggest_groups)")
    op.execute("DELETE FROM workspace_group WHERE id IN (SELECT group_id FROM suggest_groups)")
    op.execute("DROP TABLE suggest_groups")
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(op.f("ck_channel_type"), "channel", f"type IN ({TYPES})")
