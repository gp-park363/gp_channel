"""결재 문서를 한꺼번에 가려내는 조건(edoc_channel.md 7절). 통합 검색과 화면 갱신이 쓴다.

문서 하나의 판정은 permissions.py의 edoc_access가 한다. 둘은 같은 사람에게 같은 답을 내야 한다.
"""

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models import (
    Edoc,
    EdocHandoff,
    EdocHandoffTarget,
    EdocPastStep,
    EdocReference,
    EdocStep,
    MentionAck,
    Post,
    ThreadRead,
    UserDepartment,
)
from app.services.org import HeadFinder


async def readable_ids(session: AsyncSession, me: int):
    """내가 볼 수 있는 문서 번호를 고르는 질의. 지운 글은 부르는 쪽에서 거른다."""
    sent = Edoc.status != "draft"
    approved = Edoc.status == "approved"
    my_steps = (
        select(EdocStep.post_id)
        .where(EdocStep.user_id == me)
        .union(
            select(EdocPastStep.post_id).where(
                EdocPastStep.user_id == me, EdocPastStep.status != "waiting"
            )
        )
    )

    # 내가 기안·결재·합의한 문서의 앞 문서들. 거슬러 올라가며 모은다.
    followed = and_(
        sent,
        Edoc.previous_post_id.is_not(None),
        Edoc.post_id.in_(select(Post.id).where(Post.deleted_at.is_(None))),
    )
    before = (
        select(Edoc.previous_post_id.label("id"))
        .where(followed, or_(Edoc.drafter_id == me, Edoc.post_id.in_(my_steps)))
        .cte("edoc_before", recursive=True)
    )
    before = before.union(
        select(Edoc.previous_post_id).join(before, before.c.id == Edoc.post_id).where(followed)
    )

    # 내가 부서장인 소속이 전달받은 문서. 부서장이 빈 소속은 위 소속의 부서장이 본다.
    finder = await HeadFinder.load(session)
    headed = [one for one in finder.parents if finder.find(one, 0)[0] == me]
    mine = select(UserDepartment.department_id).where(UserDepartment.user_id == me)
    return select(Edoc.post_id).where(
        or_(
            Edoc.drafter_id == me,
            and_(
                sent,
                or_(
                    Edoc.post_id.in_(my_steps),
                    Edoc.post_id.in_(
                        select(EdocReference.post_id).where(EdocReference.user_id == me)
                    ),
                    Edoc.post_id.in_(
                        select(EdocHandoff.post_id)
                        .join(EdocHandoffTarget, EdocHandoffTarget.handoff_id == EdocHandoff.id)
                        .where(EdocHandoffTarget.user_id == me)
                    ),
                    Edoc.post_id.in_(
                        select(EdocHandoff.post_id).where(EdocHandoff.assignee_id == me)
                    ),
                ),
            ),
            and_(
                approved,
                or_(
                    Edoc.post_id.in_(select(before.c.id)),
                    Edoc.post_id.in_(
                        select(EdocHandoff.post_id).where(EdocHandoff.department_id.in_(headed))
                    ),
                    Edoc.visibility == "all",
                    and_(Edoc.visibility == "department", Edoc.department_id.in_(mine)),
                ),
            ),
        )
    )


async def search_condition(session: AsyncSession, me: int, parent):
    """통합 검색에 넣을 조건. 지운 문서의 대화는 나오지 않는다."""
    ids = await readable_ids(session, me)
    return or_(
        and_(Post.parent_post_id.is_(None), Post.id.in_(ids)),
        and_(parent.deleted_at.is_(None), parent.id.in_(ids)),
    )


async def activity_marker(session: AsyncSession, me: int) -> str:
    """볼 수 있는 문서의 변화 표시. 바뀌면 열린 결재 화면과 결재함을 새로 그린다.

    이어진 뒤 문서는 볼 수 없어도 진행 상태가 화면에 나오므로 상태만 함께 센다.
    값만 보내므로 내용은 드러나지 않는다.
    """
    ids = await readable_ids(session, me)
    roots = select(Post.id).where(Post.id.in_(ids), Post.deleted_at.is_(None)).cte("edoc_readable")
    family = select(roots.c.id).cte("edoc_family", recursive=True)
    following = aliased(Edoc)
    family = family.union(
        select(following.post_id).join(family, family.c.id == following.previous_post_id)
    )
    posts = select(
        func.count(),
        func.max(Post.id),
        func.max(func.greatest(Post.edited_at, Post.deleted_at)),
    ).where(
        or_(
            Post.id.in_(select(roots.c.id)),
            Post.parent_post_id.in_(select(roots.c.id)),
        )
    )

    def digest(*columns):
        return func.coalesce(func.sum(func.hashtext(func.concat_ws(":", *columns))), 0)

    steps = select(digest(EdocStep.id, EdocStep.user_id, EdocStep.status)).where(
        EdocStep.post_id.in_(select(roots.c.id))
    )
    states = select(digest(Edoc.post_id, Edoc.status, Edoc.current_step, Edoc.round)).where(
        Edoc.post_id.in_(select(family.c.id))
    )
    handoffs = select(digest(EdocHandoff.id, EdocHandoff.status, EdocHandoff.assignee_id)).where(
        EdocHandoff.post_id.in_(select(family.c.id))
    )
    # 다른 화면에서 대화를 읽으면 새 답글 표시도 지운다.
    reads = select(func.coalesce(func.sum(ThreadRead.last_reply_id), 0)).where(
        ThreadRead.user_id == me, ThreadRead.post_id.in_(select(roots.c.id))
    )
    # 멘션한 사람이 읽음 확인을 하면 답글의 확인 수가 바뀐다.
    acks = (
        select(func.count(), func.count(MentionAck.acked_at))
        .join(Post, Post.id == MentionAck.post_id)
        .where(Post.parent_post_id.in_(select(roots.c.id)))
    )
    total, newest, changed = (await session.execute(posts)).one()
    stamp = changed.timestamp() if changed else 0
    numbers = [await session.scalar(one) for one in (steps, states, handoffs, reads)]
    numbers += (await session.execute(acks)).one()
    return ":".join(str(one) for one in (total, newest or 0, f"{stamp:.3f}", *numbers))
