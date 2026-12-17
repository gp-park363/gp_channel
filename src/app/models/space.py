from datetime import datetime

from sqlalchemy import (
    ARRAY,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base

CHANNEL_TYPES = {
    "talk": "소통",
    "vote": "투표",
    "doc": "문서",
    "approval": "결재",
    "work": "업무",
    "flow": "워크플로우",
    "task": "할 일",
}
# 사람이 만들지 않는 채널. 시스템 그룹에 하나씩만 두고 전용 화면으로만 쓴다
# (mail_channel.md, suggest_channel.md, edoc_channel.md). 일정은 개인 일정이다(task_channel.md 8절).
SYSTEM_CHANNEL_TYPES = {"mail": "메일", "suggest": "건의", "edoc": "결재", "schedule": "일정"}


class WorkspaceGroup(Base):
    __tablename__ = "workspace_group"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    # 사이드바, 홈, 그룹 목록에서 보이는 순서. 시스템 관리자가 정한다.
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 그룹 안에서 채널 유형을 보여 줄 순서. 비어 있거나 빠진 유형은 CHANNEL_TYPES 순서를 따른다.
    type_order: Mapped[list[str] | None] = mapped_column(ARRAY(String(20)))
    created_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 메일, 건의처럼 시스템이 만든 그룹. 그룹 관리, 가져오기, 채널 목록에 나오지 않는다.
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class GroupManager(Base):
    """시스템 관리자가 지정한다. 그룹 안의 채널 생성과 관리를 맡는다."""

    __tablename__ = "group_manager"

    group_id: Mapped[int] = mapped_column(ForeignKey("workspace_group.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)


class Channel(Base):
    __tablename__ = "channel"
    __table_args__ = (
        CheckConstraint(
            "type IN ('talk', 'vote', 'doc', 'approval', 'work', 'flow', 'task', 'mail',"
            " 'suggest', 'edoc', 'schedule')",
            name="type",
        ),
        CheckConstraint("pin_limit >= 0", name="pin_limit"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    group_id: Mapped[int] = mapped_column(ForeignKey("workspace_group.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(100))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    pin_limit: Mapped[int] = mapped_column(Integer, default=5)
    approval_template_md: Mapped[str | None] = mapped_column(Text)
    default_publish_channel_id: Mapped[int | None] = mapped_column(ForeignKey("channel.id"))
    # 할 일 채널을 열 때의 보기: list, board, calendar. 비어 있으면 목록이다.
    default_view: Mapped[str | None] = mapped_column(String(10))

    group: Mapped[WorkspaceGroup] = relationship(lazy="joined")


class PermissionGrant(Base):
    __tablename__ = "permission_grant"
    __table_args__ = (
        UniqueConstraint("scope_type", "scope_id", "subject_type", "subject_id", name="target"),
        CheckConstraint("scope_type IN ('group', 'channel')", name="scope_type"),
        CheckConstraint("subject_type IN ('user', 'department')", name="subject_type"),
        *[
            CheckConstraint(f"{column} IN ('allow', 'deny')", name=column)
            for column in ("can_read", "can_write", "can_reply_read", "can_reply_write")
        ],
        Index("ix_permission_grant_subject", "subject_type", "subject_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    scope_type: Mapped[str] = mapped_column(String(20))
    scope_id: Mapped[int] = mapped_column(Integer)
    subject_type: Mapped[str] = mapped_column(String(20))
    subject_id: Mapped[int] = mapped_column(Integer)
    can_read: Mapped[str | None] = mapped_column(String(10))
    can_write: Mapped[str | None] = mapped_column(String(10))
    can_reply_read: Mapped[str | None] = mapped_column(String(10))
    can_reply_write: Mapped[str | None] = mapped_column(String(10))
