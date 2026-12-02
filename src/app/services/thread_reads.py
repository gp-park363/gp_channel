"""할 일·소통 채널 쓰레드의 새 답글 수. 사람마다 쓰레드를 어디까지 봤는지(thread_read)로 센다.

쓰레드를 열거나 답글을 달면 그때의 마지막 답글까지 본 것으로 적는다. 적은 적이 없으면
기능을 넣을 때 남긴 기준 번호(app_state.thread_read_baseline)까지 본 것으로 친다.
내가 쓴 답글과 지운 답글은 세지 않는다.
"""

from collections.abc import Sequence

from sqlalchemy import and_, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AppState, Post, ThreadRead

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


async def new_reply_counts(
    session: AsyncSession, post_ids: Sequence[int], user_id: int
) -> dict[int, int]:
    """글마다 내가 본 뒤 남이 단 답글 수. 없는 글은 빠진다."""
    if not post_ids:
        return {}
    start = await baseline(session)
    rows = await session.execute(
        select(Post.parent_post_id, func.count())
        .outerjoin(
            ThreadRead,
            and_(ThreadRead.user_id == user_id, ThreadRead.post_id == Post.parent_post_id),
        )
        .where(
            Post.parent_post_id.in_(post_ids),
            Post.deleted_at.is_(None),
            Post.author_id != user_id,
            Post.id > func.coalesce(ThreadRead.last_reply_id, start),
        )
        .group_by(Post.parent_post_id)
    )
    return dict(rows.all())
