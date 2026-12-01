"""mail

Revision ID: e1f2a3b4c5d6
Revises: d8a3f5c6e1b2
Create Date: 2026-12-01 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e1f2a3b4c5d6'
down_revision: Union[str, Sequence[str], None] = 'd8a3f5c6e1b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """메일(mail_channel.md). 메일 그룹과 채널은 처음 메일을 쓸 때 만든다."""
    op.add_column(
        'workspace_group',
        sa.Column('is_system', sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(
        op.f("ck_channel_type"),
        "channel",
        "type IN ('talk', 'vote', 'doc', 'approval', 'work', 'flow', 'task', 'mail')",
    )
    op.create_table(
        'mail',
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('recalled_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('forward_of_post_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['forward_of_post_id'], ['post.id'], name=op.f('fk_mail_forward_of_post_id_post')),
        sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_mail_post_id_post')),
        sa.PrimaryKeyConstraint('post_id', name=op.f('pk_mail')),
    )
    op.create_index(op.f('ix_mail_sent_at'), 'mail', ['sent_at'], unique=False)
    op.create_table(
        'mail_box',
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('role', sa.String(length=4), nullable=False),
        sa.Column('opened_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_read_post_id', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('trashed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("role IN ('from', 'to', 'cc')", name=op.f('ck_mail_box_role')),
        sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_mail_box_post_id_post')),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_mail_box_user_id_user')),
        sa.PrimaryKeyConstraint('post_id', 'user_id', name=op.f('pk_mail_box')),
    )
    op.create_index('ix_mail_box_user', 'mail_box', ['user_id', 'role', 'trashed_at'], unique=False)
    op.create_table(
        'mail_reply_target',
        sa.Column('post_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_mail_reply_target_post_id_post')),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_mail_reply_target_user_id_user')),
        sa.PrimaryKeyConstraint('post_id', 'user_id', name=op.f('pk_mail_reply_target')),
    )
    op.create_index(op.f('ix_mail_reply_target_user_id'), 'mail_reply_target', ['user_id'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_mail_reply_target_user_id'), table_name='mail_reply_target')
    op.drop_table('mail_reply_target')
    op.drop_index('ix_mail_box_user', table_name='mail_box')
    op.drop_table('mail_box')
    op.drop_index(op.f('ix_mail_sent_at'), table_name='mail')
    op.drop_table('mail')
    # 메일 글과 메일 채널, 시스템 그룹을 지운다. 첨부 파일 자체는 저장소에 남는다.
    mail_posts = "SELECT id FROM post WHERE channel_id IN (SELECT id FROM channel WHERE type = 'mail')"
    for table in ("attachment", "post_revision", "reaction", "mention_ack"):
        op.execute(f"DELETE FROM {table} WHERE post_id IN ({mail_posts})")
    op.execute(f"DELETE FROM post WHERE parent_post_id IN ({mail_posts})")
    op.execute(f"DELETE FROM post WHERE id IN ({mail_posts})")
    op.execute("DELETE FROM channel_read WHERE channel_id IN (SELECT id FROM channel WHERE type = 'mail')")
    op.execute("DELETE FROM channel WHERE type = 'mail'")
    op.execute("DELETE FROM group_manager WHERE group_id IN (SELECT id FROM workspace_group WHERE is_system)")
    op.execute("DELETE FROM workspace_group WHERE is_system")
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(
        op.f("ck_channel_type"),
        "channel",
        "type IN ('talk', 'vote', 'doc', 'approval', 'work', 'flow', 'task')",
    )
    op.drop_column('workspace_group', 'is_system')
