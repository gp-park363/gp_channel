"""할 일·일정 채널의 할 일. 제목과 본문은 글(post)에 두고, 사람·기한·상태를 여기에 둔다."""

from datetime import date, datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

TASK_STATUSES = ("todo", "doing", "review", "done", "canceled")


class Task(Base):
    __tablename__ = "task"
    __table_args__ = (
        CheckConstraint("status IN ('todo', 'doing', 'review', 'done', 'canceled')", name="status"),
        CheckConstraint("depth BETWEEN 1 AND 3", name="depth"),
        Index("ix_task_owner", "owner_id", "status", "due_date"),
    )

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    # 하위 할 일의 상위. 최상위는 비어 있고 depth가 1이다.
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("task.post_id"), index=True)
    depth: Mapped[int] = mapped_column(Integer, default=1)
    owner_id: Mapped[int] = mapped_column(ForeignKey("user.id"))
    status: Mapped[str] = mapped_column(String(10), default="todo")
    due_date: Mapped[date | None] = mapped_column(Date)
    # 비어 있으면 그날 끝까지다.
    due_time: Mapped[time | None] = mapped_column(Time)
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))


class TaskAssignee(Base):
    __tablename__ = "task_assignee"

    post_id: Mapped[int] = mapped_column(ForeignKey("task.post_id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)
    added_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TaskChange(Base):
    """책임자·담당자·기한·상태·제목을 바꾼 기록. 쓰레드에 한 줄로 보인다.

    전후 값은 바꿀 때의 표시 문구로 남긴다. 나중에 이름이 바뀌어도 기록은 그대로다.
    """

    __tablename__ = "task_change"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("task.post_id"), index=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey("user.id"))
    field: Mapped[str] = mapped_column(String(20))
    before: Mapped[str | None] = mapped_column(Text)
    after: Mapped[str | None] = mapped_column(Text)
    # 되돌린 사유, 완료 요청 의견.
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TaskApprovalTarget(Base):
    """할 일을 올릴 수 있는 결재 채널. 워크플로우의 flow_approval_target과 같다."""

    __tablename__ = "task_approval_target"

    channel_id: Mapped[int] = mapped_column(ForeignKey("channel.id"), primary_key=True)
    target_channel_id: Mapped[int] = mapped_column(ForeignKey("channel.id"), primary_key=True)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)


class TaskApproval(Base):
    """할 일에서 올린 결재."""

    __tablename__ = "task_approval"

    approval_id: Mapped[int] = mapped_column(ForeignKey("approval.id"), primary_key=True)
    task_post_id: Mapped[int] = mapped_column(ForeignKey("task.post_id"), index=True)
    created_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
