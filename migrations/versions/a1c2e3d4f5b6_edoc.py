"""edoc

Revision ID: a1c2e3d4f5b6
Revises: c9d0e1f2a3b4
Create Date: 2026-12-10 09:56:22.510245

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a1c2e3d4f5b6'
down_revision: Union[str, Sequence[str], None] = 'c9d0e1f2a3b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TYPES = "'talk', 'vote', 'doc', 'approval', 'work', 'flow', 'task', 'mail', 'suggest'"


def upgrade() -> None:
    """전자결재 1단계(edoc_channel.md). 결재 그룹과 채널은 처음 기안할 때 만든다."""
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(op.f("ck_channel_type"), "channel", f"type IN ({TYPES}, 'edoc')")
    op.create_table('edoc_counter',
    sa.Column('code', sa.String(length=10), nullable=False),
    sa.Column('year', sa.Integer(), nullable=False),
    sa.Column('last_no', sa.Integer(), nullable=False),
    sa.PrimaryKeyConstraint('code', 'year', name=op.f('pk_edoc_counter'))
    )
    op.create_table('edoc_form',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=100), nullable=False),
    sa.Column('code', sa.String(length=10), nullable=False),
    sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_edoc_form')),
    sa.UniqueConstraint('code', name=op.f('uq_edoc_form_code'))
    )
    op.create_table('edoc_form_version',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('form_id', sa.Integer(), nullable=False),
    sa.Column('version', sa.Integer(), nullable=True),
    sa.Column('definition', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('published_by', sa.Integer(), nullable=True),
    sa.Column('published_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['form_id'], ['edoc_form.id'], name=op.f('fk_edoc_form_version_form_id_edoc_form')),
    sa.ForeignKeyConstraint(['published_by'], ['user.id'], name=op.f('fk_edoc_form_version_published_by_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_edoc_form_version')),
    sa.UniqueConstraint('form_id', 'version', name='uq_edoc_form_version_version')
    )
    op.create_index('ix_edoc_form_version_draft', 'edoc_form_version', ['form_id'], unique=True, postgresql_where=sa.text('version IS NULL'))
    op.create_table('edoc_manager',
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('added_by', sa.Integer(), nullable=False),
    sa.Column('added_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['added_by'], ['user.id'], name=op.f('fk_edoc_manager_added_by_user')),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_edoc_manager_user_id_user')),
    sa.PrimaryKeyConstraint('user_id', name=op.f('pk_edoc_manager'))
    )
    op.create_table('department_receiver',
    sa.Column('department_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['department_id'], ['department.id'], name=op.f('fk_department_receiver_department_id_department')),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_department_receiver_user_id_user')),
    sa.PrimaryKeyConstraint('department_id', 'user_id', name=op.f('pk_department_receiver'))
    )
    op.create_index(op.f('ix_department_receiver_user_id'), 'department_receiver', ['user_id'], unique=False)
    op.create_table('edoc',
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('version_id', sa.Integer(), nullable=False),
    sa.Column('number', sa.String(length=30), nullable=True),
    sa.Column('drafter_id', sa.Integer(), nullable=False),
    sa.Column('department_id', sa.Integer(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('current_step', sa.Integer(), nullable=False),
    sa.Column('visibility', sa.String(length=20), nullable=False),
    sa.Column('values', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('plan', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('source_post_id', sa.Integer(), nullable=True),
    sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('retain_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('result_seen_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('draft', 'in_progress', 'approved', 'rejected', 'withdrawn')", name=op.f('ck_edoc_status')),
    sa.CheckConstraint("visibility IN ('participants', 'department', 'all')", name=op.f('ck_edoc_visibility')),
    sa.ForeignKeyConstraint(['department_id'], ['department.id'], name=op.f('fk_edoc_department_id_department')),
    sa.ForeignKeyConstraint(['drafter_id'], ['user.id'], name=op.f('fk_edoc_drafter_id_user')),
    sa.ForeignKeyConstraint(['post_id'], ['post.id'], name=op.f('fk_edoc_post_id_post')),
    sa.ForeignKeyConstraint(['source_post_id'], ['post.id'], name=op.f('fk_edoc_source_post_id_post')),
    sa.ForeignKeyConstraint(['version_id'], ['edoc_form_version.id'], name=op.f('fk_edoc_version_id_edoc_form_version')),
    sa.PrimaryKeyConstraint('post_id', name=op.f('pk_edoc')),
    sa.UniqueConstraint('number', name=op.f('uq_edoc_number'))
    )
    op.create_index(op.f('ix_edoc_drafter_id'), 'edoc', ['drafter_id'], unique=False)
    op.create_index(op.f('ix_edoc_status'), 'edoc', ['status'], unique=False)
    op.create_index(op.f('ix_edoc_version_id'), 'edoc', ['version_id'], unique=False)
    op.create_table('edoc_reference',
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['post_id'], ['edoc.post_id'], name=op.f('fk_edoc_reference_post_id_edoc')),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_edoc_reference_user_id_user')),
    sa.PrimaryKeyConstraint('post_id', 'user_id', name=op.f('pk_edoc_reference'))
    )
    op.create_index(op.f('ix_edoc_reference_user_id'), 'edoc_reference', ['user_id'], unique=False)
    op.create_table('edoc_step',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('step_no', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=10), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('comment', sa.Text(), nullable=True),
    sa.Column('acted_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("kind IN ('approve', 'agree')", name=op.f('ck_edoc_step_kind')),
    sa.CheckConstraint("status IN ('waiting', 'approved', 'rejected')", name=op.f('ck_edoc_step_status')),
    sa.ForeignKeyConstraint(['post_id'], ['edoc.post_id'], name=op.f('fk_edoc_step_post_id_edoc')),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_edoc_step_user_id_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_edoc_step')),
    sa.UniqueConstraint('post_id', 'step_no', 'user_id', name='uq_edoc_step_person')
    )
    op.create_index(op.f('ix_edoc_step_post_id'), 'edoc_step', ['post_id'], unique=False)
    op.create_index(op.f('ix_edoc_step_user_id'), 'edoc_step', ['user_id'], unique=False)
    op.add_column('department', sa.Column('head_id', sa.Integer(), nullable=True))
    op.create_foreign_key(op.f('fk_department_head_id_user'), 'department', 'user', ['head_id'], ['id'])


def downgrade() -> None:
    """결재 문서는 되돌리면 사라진다. 운영에서는 백업한 뒤에만 한다."""
    op.drop_constraint(op.f('fk_department_head_id_user'), 'department', type_='foreignkey')
    op.drop_column('department', 'head_id')
    op.drop_index(op.f('ix_edoc_step_user_id'), table_name='edoc_step')
    op.drop_index(op.f('ix_edoc_step_post_id'), table_name='edoc_step')
    op.drop_table('edoc_step')
    op.drop_index(op.f('ix_edoc_reference_user_id'), table_name='edoc_reference')
    op.drop_table('edoc_reference')
    op.drop_index(op.f('ix_edoc_version_id'), table_name='edoc')
    op.drop_index(op.f('ix_edoc_status'), table_name='edoc')
    op.drop_index(op.f('ix_edoc_drafter_id'), table_name='edoc')
    op.drop_table('edoc')
    op.drop_index(op.f('ix_department_receiver_user_id'), table_name='department_receiver')
    op.drop_table('department_receiver')
    op.drop_table('edoc_manager')
    op.drop_index('ix_edoc_form_version_draft', table_name='edoc_form_version', postgresql_where=sa.text('version IS NULL'))
    op.drop_table('edoc_form_version')
    op.drop_table('edoc_form')
    op.drop_table('edoc_counter')
    channels = "SELECT id FROM channel WHERE type = 'edoc'"
    posts = f"SELECT id FROM post WHERE channel_id IN ({channels})"
    for table in ("attachment", "post_revision", "reaction", "mention_ack"):
        op.execute(f"DELETE FROM {table} WHERE post_id IN ({posts})")
    op.execute(f"DELETE FROM post WHERE parent_post_id IN ({posts})")
    op.execute(f"DELETE FROM post WHERE id IN ({posts})")
    op.execute(f"DELETE FROM channel_read WHERE channel_id IN ({channels})")
    groups = f"SELECT group_id FROM channel WHERE type = 'edoc'"
    op.execute(f"CREATE TEMP TABLE edoc_groups AS {groups}")
    op.execute("DELETE FROM channel WHERE type = 'edoc'")
    op.execute("DELETE FROM group_manager WHERE group_id IN (SELECT group_id FROM edoc_groups)")
    op.execute("DELETE FROM workspace_group WHERE id IN (SELECT group_id FROM edoc_groups)")
    op.execute("DROP TABLE edoc_groups")
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(op.f("ck_channel_type"), "channel", f"type IN ({TYPES})")
