"""전자결재(edoc_channel.md). 문서는 결재 시스템 채널의 최상위 글이고, 대화는 그 쓰레드 답글이다."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

EDOC_STATUSES = {
    "draft": "임시저장",
    "in_progress": "결재 중",
    "approved": "승인",
    "rejected": "반려",
    "withdrawn": "회수",
}
EDOC_STEP_KINDS = {"approve": "결재", "agree": "합의"}


class EdocManager(Base):
    """시스템 관리자가 지정한 결재 관리자. 양식을 관리한다. 시스템 관리자는 행 없이 관리자다."""

    __tablename__ = "edoc_manager"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    added_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class EdocForm(Base):
    """양식. 이름과 머리글은 마지막으로 발행한 판(발행 전이면 초안)의 것이다."""

    __tablename__ = "edoc_form"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    code: Mapped[str] = mapped_column(String(10), unique=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())


class EdocFormVersion(Base):
    """양식의 항목과 결재선. 발행하면 판 번호가 붙고 고치지 않는다. 번호가 비면 초안이다."""

    __tablename__ = "edoc_form_version"
    __table_args__ = (
        UniqueConstraint("form_id", "version", name="uq_edoc_form_version_version"),
        Index(
            "ix_edoc_form_version_draft",
            "form_id",
            unique=True,
            postgresql_where=text("version IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    form_id: Mapped[int] = mapped_column(ForeignKey("edoc_form.id"))
    version: Mapped[int | None] = mapped_column(Integer)
    definition: Mapped[dict] = mapped_column(JSONB)
    published_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Edoc(Base):
    """결재 문서. 제목은 글(post)에 둔다."""

    __tablename__ = "edoc"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'in_progress', 'approved', 'rejected', 'withdrawn')",
            name="status",
        ),
        CheckConstraint("visibility IN ('participants', 'department', 'all')", name="visibility"),
    )

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("edoc_form_version.id"), index=True)
    # 상신할 때 붙인다.
    number: Mapped[str | None] = mapped_column(String(30), unique=True)
    drafter_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    current_step: Mapped[int] = mapped_column(Integer, default=0)
    # 승인된 뒤 참여자 말고 더 볼 수 있는 사람. 상신할 때 양식에서 복사한다.
    visibility: Mapped[str] = mapped_column(String(20), default="participants")
    values: Mapped[dict] = mapped_column(JSONB, default=dict)
    # 임시저장 동안 기안자가 고른 결재선과 참조자. 상신하면 edoc_step과 edoc_reference로 옮긴다.
    plan: Mapped[dict] = mapped_column(JSONB, default=dict)
    # 다시 기안의 원본.
    source_post_id: Mapped[int | None] = mapped_column(ForeignKey("post.id"))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retain_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 기안자가 승인·반려 결과를 본 때. 비어 있으면 "결재 결과"에 남는다.
    result_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocStep(Base):
    """상신할 때 사람으로 푼 결재선. 합의는 같은 step_no에 여러 명이 들어간다."""

    __tablename__ = "edoc_step"
    __table_args__ = (
        UniqueConstraint("post_id", "step_no", "user_id", name="uq_edoc_step_person"),
        CheckConstraint("kind IN ('approve', 'agree')", name="kind"),
        CheckConstraint("status IN ('waiting', 'approved', 'rejected')", name="status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("edoc.post_id"), index=True)
    step_no: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(10))
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    status: Mapped[str] = mapped_column(String(10), default="waiting")
    comment: Mapped[str | None] = mapped_column(Text)
    acted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocReference(Base):
    """참조자. 상신된 뒤 문서를 읽고 의견을 남긴다."""

    __tablename__ = "edoc_reference"

    post_id: Mapped[int] = mapped_column(ForeignKey("edoc.post_id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocCounter(Base):
    """문서번호. 양식이 머리글을 바꾸어도 겹치지 않게 양식이 아니라 머리글로 센다."""

    __tablename__ = "edoc_counter"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_no: Mapped[int] = mapped_column(Integer, default=0)
