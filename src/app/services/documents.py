from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.markdown import render_markdown
from app.models import Attachment, Channel, Post, PostRevision, User
from app.services.permissions import ChannelAccess

DOCUMENT_LIMIT = 500


@dataclass(frozen=True)
class DocumentRow:
    post_id: int
    title: str
    author_name: str
    updated_at: datetime
    versions: int


async def document_rows(
    session: AsyncSession, channel: Channel, access: ChannelAccess, user_id: int
) -> list[DocumentRow]:
    """최근에 고친 문서부터. 쓰기만 있는 사람은 자기 문서만 본다."""
    versions = (
        select(PostRevision.post_id, func.count().label("versions"))
        .group_by(PostRevision.post_id)
        .subquery()
    )
    updated = func.coalesce(Post.edited_at, Post.created_at)
    query = (
        select(Post, User.name, updated, func.coalesce(versions.c.versions, 0))
        .join(User, User.id == Post.author_id)
        .outerjoin(versions, versions.c.post_id == Post.id)
        .where(Post.channel_id == channel.id, Post.parent_post_id.is_(None))
        .order_by(updated.desc())
        .limit(DOCUMENT_LIMIT)
    )
    if not access.read:
        query = query.where(Post.author_id == user_id)
    rows = await session.execute(query)
    return [
        DocumentRow(post.id, post.title or "(제목 없음)", name, when, count)
        for post, name, when, count in rows
    ]


@dataclass(frozen=True)
class VersionRow:
    """문서의 한 버전. 만든 사람과 시각은 그 버전을 저장한 사람과 시각이다."""

    version: int
    title: str | None
    html: str
    made_by: str
    made_at: datetime
    files: list[Attachment]
    current: bool


def in_version(file: Attachment, version: int) -> bool:
    return file.added_version <= version and (
        file.removed_version is None or file.removed_version > version
    )


async def version_rows(session: AsyncSession, post: Post) -> list[VersionRow]:
    """최근 버전부터. 이전 버전(PostRevision v)은 v+1을 만든 사람이 고치기 전의 내용이다."""
    revisions = list(
        await session.scalars(
            select(PostRevision)
            .where(PostRevision.post_id == post.id)
            .order_by(PostRevision.version)
        )
    )
    files = list(
        await session.scalars(
            select(Attachment)
            .where(Attachment.post_id == post.id, Attachment.deleted_at.is_(None))
            .order_by(Attachment.id)
        )
    )
    people = {post.author_id} | {revision.edited_by for revision in revisions}
    names = dict(
        (await session.execute(select(User.id, User.name).where(User.id.in_(people)))).all()
    )
    # 버전 1은 처음 올린 사람, 버전 k는 이전 버전 k-1을 고친 사람이 만들었다.
    makers = [(post.author_id, post.created_at)] + [
        (revision.edited_by, revision.created_at) for revision in revisions
    ]
    contents = [(revision.title, revision.body_md) for revision in revisions] + [
        (post.title, post.body_md)
    ]
    current = len(contents)
    rows = [
        VersionRow(
            version=number,
            title=title,
            html=render_markdown(body),
            made_by=names.get(makers[number - 1][0], ""),
            made_at=makers[number - 1][1],
            files=[file for file in files if in_version(file, number)],
            current=number == current,
        )
        for number, (title, body) in enumerate(contents, start=1)
    ]
    return rows[::-1]
