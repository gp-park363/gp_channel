from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class Post(Base):
    __tablename__ = "post"
    __table_args__ = (
        Index("ix_post_channel_top", "channel_id", "parent_post_id", "id"),
        # 검색(F-15)의 부분 일치가 전체 스캔이 되지 않게 한다. pg_trgm이 필요하다.
        Index(
            "ix_post_body_trgm",
            "body_md",
            postgresql_using="gin",
            postgresql_ops={"body_md": "gin_trgm_ops"},
        ),
        Index(
            "ix_post_title_trgm",
            "title",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channel.id"))
    parent_post_id: Mapped[int | None] = mapped_column(ForeignKey("post.id"), index=True)
    author_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    body_md: Mapped[str] = mapped_column(Text)
    # 문서 채널의 문서 제목. 다른 글은 비어 있다.
    title: Mapped[str | None] = mapped_column(String(200))
    # 상신 전 결재 문서. 작성자 외에는 어디에도 보이지 않는다.
    is_draft: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pinned_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))


class PostRevision(Base):
    __tablename__ = "post_revision"

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str | None] = mapped_column(String(200))
    body_md: Mapped[str] = mapped_column(Text)
    edited_by: Mapped[int] = mapped_column(ForeignKey("user.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Attachment(Base):
    __tablename__ = "attachment"

    id: Mapped[int] = mapped_column(primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), index=True)
    file_name: Mapped[str] = mapped_column(String(255))
    storage_key: Mapped[str] = mapped_column(String(255), unique=True)
    size: Mapped[int] = mapped_column(BigInteger)
    mime: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # 글과 같이 자리만 지운다. 저장소의 파일과 행은 이력으로 남긴다.
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_by: Mapped[int | None] = mapped_column(ForeignKey("user.id"))
    # 문서는 파일을 바꿔도 이전 버전의 파일을 남긴다(F-41). 버전 k의 파일은
    # added_version <= k 이고 removed_version이 비었거나 k보다 큰 파일이다.
    added_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    removed_version: Mapped[int | None] = mapped_column(Integer)

    @property
    def is_image(self) -> bool:
        return self.mime.startswith("image/")


class MentionAck(Base):
    """멘션 대상자마다 한 행이다. acked_at이 비어 있으면 미확인이다."""

    __tablename__ = "mention_ack"
    __table_args__ = (
        Index(
            "ix_mention_ack_pending",
            "user_id",
            postgresql_where=text("acked_at IS NULL"),
        ),
    )

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    # 직접 멘션이면 비어 있고, @소속으로 펼쳐졌으면 그 소속이다.
    source_department_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"))
    acked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Reaction(Base):
    __tablename__ = "reaction"

    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    emoji: Mapped[str] = mapped_column(String(16), primary_key=True)


class ChannelRead(Base):
    """사람마다 채널을 어디까지 읽었는지. 이 번호보다 큰 채널 글이 새 글이다.

    처음 채널 목록에 보일 때 그때의 마지막 글 번호로 만든다.
    그래야 예전 글이 한꺼번에 새 글로 뜨지 않는다.
    first_seen_post_id는 그때 채널에 있던 답글까지 넣은 마지막 번호다. 움직이지 않는다.
    한 번도 열지 않은 쓰레드는 이 번호까지 본 것으로 쳐서, 나중에 들어온 사람에게
    예전 답글이 새 답글로 뜨지 않게 한다(thread_reads).
    """

    __tablename__ = "channel_read"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channel.id"), primary_key=True)
    last_post_id: Mapped[int] = mapped_column(Integer, default=0)
    first_seen_post_id: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )


class ThreadRead(Base):
    """사람마다 할 일 쓰레드를 어디까지 봤는지. 이 번호보다 큰 남의 답글이 새 답글이다.

    쓰레드를 처음 열 때 생긴다. 행이 없으면 app_state의 thread_read_baseline까지 본 것으로 친다.
    그래야 기능을 넣기 전 답글이 한꺼번에 새 답글로 뜨지 않는다.
    """

    __tablename__ = "thread_read"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    post_id: Mapped[int] = mapped_column(ForeignKey("post.id"), primary_key=True)
    last_reply_id: Mapped[int] = mapped_column(Integer, default=0)


class AppState(Base):
    """시스템이 한 번 정해 두는 값. 키마다 숫자 하나다."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger, default=0)
