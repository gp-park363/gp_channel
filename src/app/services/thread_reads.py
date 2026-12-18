"""할 일·소통 채널 쓰레드의 새 답글 수. 사람마다 쓰레드를 어디까지 봤는지(thread_read)로 센다.

쓰레드를 열거나 답글을 달면 그때의 마지막 답글까지 본 것으로 적는다. 적은 적이 없으면
기능을 넣을 때 남긴 기준 번호(app_state.thread_read_baseline)와, 채널을 처음 볼 때 적은
번호(channel_read.first_seen_post_id) 중 큰 쪽까지 본 것으로 친다.
내가 쓴 답글과 지운 답글은 세지 않는다.
"""

from collections.abc import Iterable, Sequence

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import AppState, ChannelRead, Post, ThreadRead

BASELINE_KEY = "thread_read_baseline"
# 새 답글 수를 보여 주는 채널. 이 채널의 쓰레드만 읽은 위치를 적는다.
TRACKED_TYPES = ("task", "talk")


async def baseline(session: AsyncSession) -> int:
    return await session.scalar(select(AppState.value).where(AppState.key == BASELINE_KEY)) or 0


async def mark_read(session: AsyncSession, user_id: int, post_id: int) -> None:
    """지금 있는 마지막 답글까지 본 것으로 적는다. 늦게 온 요청이 앞당기지 않게 큰 쪽을 남긴다."""
    last = await session.scalar(select(func.max(Post.id)).where(Post.parent_post_id == post_id))
    statement = insert(ThreadRead).values(
        user_id=user_id, post_id=post_id, last_reply_id=last or post_id
    )
    newer = func.greatest(ThreadRead.last_reply_id, statement.excluded.last_reply_id)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[ThreadRead.user_id, ThreadRead.post_id],
            set_={"last_reply_id": newer},
        )
    )


def _new_replies(user_id: int, start: int):
    """내가 본 뒤 남이 단 답글을 고르는 조건. ThreadRead와 ChannelRead를 바깥 조인해 쓴다."""
    seen = func.coalesce(
        ThreadRead.last_reply_id,
        func.greatest(start, func.coalesce(ChannelRead.first_seen_post_id, 0)),
    )
    return (
        Post.deleted_at.is_(None),
        Post.author_id != user_id,
        Post.id > seen,
    )


def _joined(query, user_id: int):
    return query.outerjoin(
        ThreadRead,
        and_(ThreadRead.user_id == user_id, ThreadRead.post_id == Post.parent_post_id),
    ).outerjoin(
        ChannelRead,
        and_(ChannelRead.user_id == user_id, ChannelRead.channel_id == Post.channel_id),
    )


async def new_reply_counts(
    session: AsyncSession, post_ids: Sequence[int], user_id: int
) -> dict[int, int]:
    """글마다 내가 본 뒤 남이 단 답글 수. 없는 글은 빠진다."""
    if not post_ids:
        return {}
    start = await baseline(session)
    rows = await session.execute(
        _joined(select(Post.parent_post_id, func.count()), user_id)
        .where(Post.parent_post_id.in_(post_ids), *_new_replies(user_id, start))
        .group_by(Post.parent_post_id)
    )
    return dict(rows.all())


async def channel_reply_counts(
    session: AsyncSession, user_id: int, channel_ids: Iterable[int]
) -> dict[int, int]:
    """채널마다 내가 본 뒤 남이 단 새 답글 수. 0인 채널은 빠진다.

    지운 글과 임시저장에 달린 답글은 화면에 보이지 않으므로 세지 않는다.
    답글읽기 권한을 따지는 것은 부르는 쪽(navigation)이 한다.
    """
    wanted = set(channel_ids)
    if not wanted:
        return {}
    start = await baseline(session)
    parent = aliased(Post)
    rows = await session.execute(
        _joined(select(Post.channel_id, func.count()), user_id)
        .join(parent, parent.id == Post.parent_post_id)
        .where(
            Post.channel_id.in_(wanted),
            parent.deleted_at.is_(None),
            parent.is_draft.is_(False),
            *_new_replies(user_id, start),
        )
        .group_by(Post.channel_id)
    )
    return dict(rows.all())
