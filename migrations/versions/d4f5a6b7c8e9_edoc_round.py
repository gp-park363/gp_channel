"""edoc round

Revision ID: d4f5a6b7c8e9
Revises: c3e4f5a6b7d8
Create Date: 2026-12-10 17:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'd4f5a6b7c8e9'
down_revision: Union[str, Sequence[str], None] = 'c3e4f5a6b7d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """회수·반려된 문서를 같은 번호로 다시 상신한다(edoc_channel.md 5절). 지난 차수를 이력으로 남긴다."""
    op.add_column('edoc', sa.Column('round', sa.Integer(), server_default='1', nullable=False))
    op.add_column('edoc', sa.Column('revision_of', sa.Integer(), nullable=True))
    op.create_foreign_key(op.f('fk_edoc_revision_of_post'), 'edoc', 'post', ['revision_of'], ['id'])
    op.create_index(op.f('ix_edoc_revision_of'), 'edoc', ['revision_of'], unique=False)
    op.create_table('edoc_round',
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('round', sa.Integer(), nullable=False),
    sa.Column('version_id', sa.Integer(), nullable=False),
    sa.Column('department_id', sa.Integer(), nullable=True),
    sa.Column('title', sa.String(length=200), nullable=False),
    sa.Column('values', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('submitted_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('rejected', 'withdrawn')", name=op.f('ck_edoc_round_status')),
    sa.ForeignKeyConstraint(['department_id'], ['department.id'], name=op.f('fk_edoc_round_department_id_department')),
    sa.ForeignKeyConstraint(['post_id'], ['edoc.post_id'], name=op.f('fk_edoc_round_post_id_edoc')),
    sa.ForeignKeyConstraint(['version_id'], ['edoc_form_version.id'], name=op.f('fk_edoc_round_version_id_edoc_form_version')),
    sa.PrimaryKeyConstraint('post_id', 'round', name=op.f('pk_edoc_round'))
    )
    op.create_table('edoc_past_step',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('post_id', sa.Integer(), nullable=False),
    sa.Column('round', sa.Integer(), nullable=False),
    sa.Column('step_no', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=10), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=10), nullable=False),
    sa.Column('comment', sa.Text(), nullable=True),
    sa.Column('acted_at', sa.DateTime(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['post_id', 'round'], ['edoc_round.post_id', 'edoc_round.round'], name='fk_edoc_past_step_round'),
    sa.ForeignKeyConstraint(['user_id'], ['user.id'], name=op.f('fk_edoc_past_step_user_id_user')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_edoc_past_step'))
    )
    op.create_index(op.f('ix_edoc_past_step_post_id'), 'edoc_past_step', ['post_id'], unique=False)
    op.create_index(op.f('ix_edoc_past_step_user_id'), 'edoc_past_step', ['user_id'], unique=False)


def downgrade() -> None:
    op.drop_table('edoc_past_step')
    op.drop_table('edoc_round')
    op.drop_index(op.f('ix_edoc_revision_of'), table_name='edoc')
    op.drop_constraint(op.f('fk_edoc_revision_of_post'), 'edoc', type_='foreignkey')
    op.drop_column('edoc', 'revision_of')
    op.drop_column('edoc', 'round')
