"""메일(mail_channel.md). 메일은 메일 채널의 최상위 글이고, 회신은 그 쓰레드 답글이다."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

MAIL_ROLES = {"from": "보낸 사람", "to": "받는 사람", "cc": "참조"}


class Mail(Base):
    """메일 한 통의 상태. 임시저장 동안에는 sent_at이 비어 있다."""

    __tablename__ = "mail"

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    recalled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 전달한 원 메일. 원 메일의 참여자에게만 링크가 열린다.
    forward_of_post_id: Mapped[int | None] = mapped_column(ForeignKey("post.id"))


class MailBox(Base):
    """참여자와 그 사람의 보관함 상태. 보낸 사람도 from 행으로 들어간다."""

    __tablename__ = "mail_box"
    __table_args__ = (
        CheckConstraint("role IN ('from', 'to', 'cc')", name="role"),
        Index("ix_mail_box_user", "user_id", "role", "trashed_at"),
    )

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(4))
    # 받는 사람·참조가 처음 연 시각(수신 확인). 보낸 사람만 본다.
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 이 번호까지 읽었다. 메일이나 볼 수 있는 남의 회신이 더 크면 안 읽음이다.
    last_read_post_id: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    trashed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MailReplyTarget(Base):
    """특정인 회신의 대상. 행이 없는 회신은 전체 회신이다."""

    __tablename__ = "mail_reply_target"

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)
