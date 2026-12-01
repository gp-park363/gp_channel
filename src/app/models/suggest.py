"""시스템 건의(suggest_channel.md). 건의는 건의 채널의 최상위 글이고, 대화는 그 쓰레드 답글이다."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

SUGGEST_STATUSES = {
    "registered": "등록",
    "accepted": "접수",
    "confirmed": "확정",
    "done": "완료",
}
SUGGEST_RESULTS = {
    "explain": "기능 설명",
    "improve": "기능 개선",
    "separate": "별도 진행",
    "duplicate": "중복",
    "other": "기타",
}


class Suggestion(Base):
    """건의 한 건의 처리 상태. 완료 결과는 완료일 때만 있다."""

    __tablename__ = "suggestion"
    __table_args__ = (
        CheckConstraint("status IN ('registered', 'accepted', 'confirmed', 'done')", name="status"),
        CheckConstraint(
            "result IS NULL OR result IN ('explain', 'improve', 'separate', 'duplicate', 'other')",
            name="result",
        ),
    )

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    status: Mapped[str] = mapped_column(String(10), default="registered", index=True)
    result: Mapped[str | None] = mapped_column(String(10))
    result_note: Mapped[str | None] = mapped_column(String(500))
    # 완료 직전 상태(접수, 확정 또는 등록). 완료를 되돌릴 때 이리로 간다.
    done_from: Mapped[str | None] = mapped_column(String(10))
    status_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_changed_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))


class SuggestionMember(Base):
    """건의의 참여자. 등록자(author)와 관리자가 추가한 사람(added)이다."""

    __tablename__ = "suggestion_member"
    __table_args__ = (CheckConstraint("role IN ('author', 'added')", name="role"),)

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)
    role: Mapped[str] = mapped_column(String(6))
    added_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SuggestionRead(Base):
    """읽은 위치. 참여자가 아닌 관리자도 쓰므로 명단과 나눈다."""

    __tablename__ = "suggestion_read"

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    last_read_post_id: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))


class SuggestManager(Base):
    """시스템 관리자가 지정한 건의 관리자. 시스템 관리자는 행 없이 관리자다."""

    __tablename__ = "suggest_manager"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    added_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
