"""할 일 채널의 할 일. 제목과 본문은 글(post)에 두고, 사람·기한·상태를 여기에 둔다."""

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
    # 시작일(선택). 비어 있는 할 일을 시작하면 그날로 채운다.
    start_date: Mapped[date | None] = mapped_column(Date)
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
    """할 일의 책임자·담당자·기한·상태·제목, 일정의 일시·장소·참석자를 바꾼 기록.

    쓰레드에 한 줄로 보인다.

    전후 값은 바꿀 때의 표시 문구로 남긴다. 나중에 이름이 바뀌어도 기록은 그대로다.
    """

    __tablename__ = "task_change"

    id: Mapped[int] = mapped_column(primary_key=True)
    # 할 일과 일정이 함께 쓴다. 그래서 글을 가리킨다.
    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), index=True)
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


EVENT_RESPONSES = {"yes": "참석", "no": "불참", "maybe": "미정"}


class ScheduleEvent(Base):
    """개인 일정. 제목과 본문은 글에 두고, 글은 시스템 그룹의 일정 채널에 둔다.

    종일 일정은 시작을 그날 0시(한국 시간), 끝을 마지막 날 다음 날 0시로 둔다.
    """

    __tablename__ = "event"
    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="period"),
        Index("ix_event_starts_at", "starts_at"),
    )

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    location: Mapped[str | None] = mapped_column(String(100))
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    canceled_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))


class EventAttendee(Base):
    __tablename__ = "event_attendee"
    __table_args__ = (CheckConstraint("response IN ('yes', 'no', 'maybe')", name="response"),)

    post_id: Mapped[int] = mapped_column(ForeignKey("event.post_id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)
    # 비어 있으면 아직 응답하지 않았다.
    response: Mapped[str | None] = mapped_column(String(10))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TaskDigestRun(Base):
    """오전 8시·오후 1시 모아 보기 알림을 넣은 회차. 서버가 여럿이어도 한 번만 넣는다."""

    __tablename__ = "task_digest_run"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    slot: Mapped[str] = mapped_column(String(10), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
