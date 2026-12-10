"""전자결재(edoc_channel.md). 문서는 결재 시스템 채널의 최상위 글이고, 대화는 그 쓰레드 답글이다."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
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
EDOC_HANDOFF_STATUSES = {
    "waiting": "접수 대기",
    "processing": "처리 중",
    "done": "처리 완료",
    "returned": "반송",
    "ended": "종료",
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
    # 연계 결재의 앞 문서. 앞 문서를 접수한 사람이 이어서 기안한 것이다.
    previous_post_id: Mapped[int | None] = mapped_column(ForeignKey("post.id"), index=True)
    # 몇 번째 상신인가. 회수·반려된 문서를 고쳐 다시 상신하면 하나씩 는다.
    round: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # 이 임시저장이 고치고 있는 문서. 상신하면 그 문서에 합치고 임시저장은 지운다.
    revision_of: Mapped[int | None] = mapped_column(ForeignKey("post.id"), index=True)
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


class EdocRound(Base):
    """회수·반려로 끝난 지난 차수의 사본. 다시 상신할 때 남긴다.

    첨부는 문서에 그대로 두고 Attachment의 added_version, removed_version으로 차수를 가린다.
    """

    __tablename__ = "edoc_round"
    __table_args__ = (CheckConstraint("status IN ('rejected', 'withdrawn')", name="status"),)

    post_id: Mapped[int] = mapped_column(ForeignKey("edoc.post_id"), primary_key=True)
    round: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    version_id: Mapped[int] = mapped_column(ForeignKey("edoc_form_version.id"))
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    title: Mapped[str] = mapped_column(String(200))
    values: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(20))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocPastStep(Base):
    """지난 차수의 결재선. EdocStep에는 지금 차수만 둔다."""

    __tablename__ = "edoc_past_step"
    __table_args__ = (
        ForeignKeyConstraint(
            ["post_id", "round"],
            ["edoc_round.post_id", "edoc_round.round"],
            name="fk_edoc_past_step_round",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(Integer, index=True)
    round: Mapped[int] = mapped_column(Integer)
    step_no: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(10))
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    status: Mapped[str] = mapped_column(String(10))
    comment: Mapped[str | None] = mapped_column(Text)
    acted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocReference(Base):
    """참조자. 상신된 뒤 문서를 읽고 의견을 남긴다."""

    __tablename__ = "edoc_reference"

    post_id: Mapped[int] = mapped_column(ForeignKey("edoc.post_id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocHandoff(Base):
    """승인된 문서를 다른 부서에 전달한 기록. 다시 보내면 행이 늘고 마지막 행이 지금 상태다."""

    __tablename__ = "edoc_handoff"
    __table_args__ = (
        CheckConstraint("kind IN ('receive', 'next')", name="kind"),
        CheckConstraint(
            "status IN ('waiting', 'processing', 'done', 'returned', 'ended')", name="status"
        ),
        Index(
            "ix_edoc_handoff_open",
            "post_id",
            unique=True,
            postgresql_where=text("status IN ('waiting', 'processing')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("edoc.post_id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    # 보내려는데 부서가 이미 없어졌으면 비운 채 반송으로 남긴다.
    department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    status: Mapped[str] = mapped_column(String(20))
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"), index=True)
    # 반송 사유 또는 처리 결과
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    # 기안자가 처리 완료를 본 때
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EdocHandoffTarget(Base):
    """전달받은 사람. 보낼 때 복사하므로 나중에 기본 접수자가 바뀌어도 그대로다."""

    __tablename__ = "edoc_handoff_target"

    handoff_id: Mapped[int] = mapped_column(ForeignKey("edoc_handoff.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)


class EdocCounter(Base):
    """문서번호. 양식이 머리글을 바꾸어도 겹치지 않게 양식이 아니라 머리글로 센다."""

    __tablename__ = "edoc_counter"

    code: Mapped[str] = mapped_column(String(10), primary_key=True)
    year: Mapped[int] = mapped_column(Integer, primary_key=True)
    last_no: Mapped[int] = mapped_column(Integer, default=0)
