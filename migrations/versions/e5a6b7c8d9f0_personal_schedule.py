"""personal schedule

Revision ID: e5a6b7c8d9f0
Revises: d4f5a6b7c8e9
Create Date: 2026-12-17 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e5a6b7c8d9f0'
down_revision: Union[str, Sequence[str], None] = 'd4f5a6b7c8e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TYPES = "'talk', 'vote', 'doc', 'approval', 'work', 'flow', 'task', 'mail', 'suggest', 'edoc'"
EVENT_POSTS = "SELECT post_id FROM event"


def upgrade() -> None:
    """일정을 할 일 채널에서 빼 개인 일정으로 옮긴다(task_channel.md 8절).

    일정 그룹과 채널은 시스템 그룹으로 하나만 둔다. 일정이 있으면 지금 만들어 일정과 답글을
    옮기고, 없으면 처음 일정을 올릴 때 만든다. 옮긴 뒤에는 올린 사람과 참석자만 본다.
    """
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(
        op.f("ck_channel_type"), "channel", f"type IN ({TYPES}, 'schedule')"
    )
    op.execute(
        "INSERT INTO workspace_group (name, created_by, is_system, sort_order) "
        "SELECT '일정', min(post.author_id), true, 0 FROM event "
        "JOIN post ON post.id = event.post_id HAVING count(*) > 0"
    )
    op.execute(
        "INSERT INTO channel (group_id, type, name, sort_order, pin_limit) "
        "SELECT max(id), 'schedule', '일정', 0, 0 FROM workspace_group "
        "WHERE is_system AND name = '일정' HAVING count(*) > 0"
    )
    moved = f"id IN ({EVENT_POSTS}) OR parent_post_id IN ({EVENT_POSTS})"
    op.execute(
        "UPDATE post SET channel_id = (SELECT id FROM channel WHERE type = 'schedule'), "
        f"pinned_at = NULL, pinned_by = NULL WHERE {moved}"
    )


def downgrade() -> None:
    """옮긴 일정은 원래 채널을 알 수 없어 되돌리지 않는다. 일정 채널이 비어 있을 때만 내린다."""
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM channel WHERE type = 'schedule') THEN "
        "RAISE EXCEPTION '일정 채널이 있어 되돌릴 수 없습니다'; END IF; END $$"
    )
    op.drop_constraint(op.f("ck_channel_type"), "channel", type_="check")
    op.create_check_constraint(op.f("ck_channel_type"), "channel", f"type IN ({TYPES})")
