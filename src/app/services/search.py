"""F-15: 볼 수 있는 글만 찾는다. 채널 권한 판정 결과를 그대로 SQL 조건으로 옮긴다."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.orm import aliased

from app.core.markdown import plain_summary
from app.models import Approval, Channel, Edoc, Post, ScheduleEvent, User, WorkspaceGroup
from app.services.edoc_views import search_condition as edoc_search
from app.services.events import my_events
from app.services.mail import find_mail_channel, search_condition
from app.services.permissions import Authorizer
from app.services.suggest import find_suggest_channel
from app.services.suggest import search_condition as suggest_search

RESULT_LIMIT = 50
SNIPPET = 80


@dataclass(frozen=True)
class SearchResult:
    href: str
    channel_name: str
    author_name: str
    created_at: datetime
    title: str | None
    snippet: str
    is_reply: bool


def snippet(text: str, query: str) -> str:
    plain = plain_summary(text, limit=4000)
    found = plain.lower().find(query.lower())
    start = max(found - SNIPPET // 3, 0) if found >= 0 else 0
    piece = plain[start : start + SNIPPET]
    return ("…" if start else "") + piece + ("…" if start + SNIPPET < len(plain) else "")


async def search_posts(
    authz: Authorizer,
    query: str,
    group_id: int | None = None,
    channel_id: int | None = None,
) -> list[SearchResult]:
    session = authz.session
    channels = select(Channel).join(WorkspaceGroup).where(WorkspaceGroup.archived_at.is_(None))
    if group_id is not None:
        channels = channels.where(Channel.group_id == group_id)
    if channel_id is not None:
        channels = channels.where(Channel.id == channel_id)
    read, write_only, replies = set(), set(), set()
    for channel in await session.scalars(channels):
        access = await authz.access(channel)
        if access.read:
            read.add(channel.id)
        elif access.write:
            write_only.add(channel.id)
        if access.reply_read:
            replies.add(channel.id)
    me = authz.user.id
    parent = aliased(Post)
    # 메일은 채널 권한이 아니라 메일마다 참여자로 판정한다. 범위를 좁히지 않은 검색에만 넣는다.
    mail = await find_mail_channel(session) if group_id is None and channel_id is None else None
    # 건의도 같다. 건의마다 참여자와 건의 관리자만 찾는다(suggest_channel.md).
    suggest = (
        await find_suggest_channel(session) if group_id is None and channel_id is None else None
    )
    manager = await authz.is_suggest_manager() if suggest else False
    # 결재 문서도 문서마다 참여자로 판정한다(edoc_channel.md).
    edoc = (
        await edoc_search(session, me, parent) if group_id is None and channel_id is None else None
    )
    # 개인 일정은 올린 사람과 참석자만 찾는다.
    events = (
        my_events(me).with_only_columns(ScheduleEvent.post_id)
        if group_id is None and channel_id is None
        else None
    )
    if not (read or write_only or mail or suggest) and edoc is None and events is None:
        return []

    approval = aliased(Approval)
    root_visible = or_(
        Post.channel_id.in_(read),
        and_(Post.channel_id.in_(write_only), Post.author_id == me),
    )
    reply_visible = and_(
        Post.channel_id.in_(replies) if replies else false(),
        or_(
            parent.channel_id.in_(read),
            and_(parent.channel_id.in_(write_only), parent.author_id == me),
        ),
    )
    rows = await session.execute(
        select(Post, Channel.name, User.name, approval.title, parent.id, Channel.type, Edoc.number)
        .join(Channel, Channel.id == Post.channel_id)
        .join(User, User.id == Post.author_id)
        .outerjoin(parent, parent.id == Post.parent_post_id)
        .outerjoin(approval, approval.post_id == Post.id)
        .outerjoin(Edoc, Edoc.post_id == Post.id)
        .where(
            Post.deleted_at.is_(None),
            or_(Post.is_draft.is_(False), Post.author_id == me),
            or_(
                and_(Post.parent_post_id.is_(None), root_visible),
                and_(Post.parent_post_id.is_not(None), reply_visible),
                and_(Post.channel_id == mail.id, search_condition(me, parent)) if mail else false(),
                and_(Post.channel_id == suggest.id, suggest_search(me, manager, parent))
                if suggest
                else false(),
                and_(Channel.type == "edoc", edoc) if edoc is not None else false(),
                and_(
                    Channel.type == "schedule",
                    func.coalesce(Post.parent_post_id, Post.id).in_(events),
                )
                if events is not None
                else false(),
            ),
            or_(
                Post.body_md.icontains(query, autoescape=True),
                Post.title.icontains(query, autoescape=True),
                approval.title.icontains(query, autoescape=True),
                Edoc.number.icontains(query, autoescape=True),
            ),
        )
        .order_by(Post.id.desc())
        .limit(RESULT_LIMIT)
    )
    results = []
    for post, channel_name, author_name, approval_title, parent_id, channel_type, number in rows:
        root = parent_id or post.id
        # 답글의 원글이 결재면 /posts/{id}가 결재 화면으로 넘겨 준다.
        page = f"/approvals/{root}" if approval_title else f"/posts/{root}"
        if channel_type == "mail":
            page = f"/mail/{root}"
        if channel_type == "suggest":
            page = f"/suggest/{root}"
        if channel_type == "edoc":
            page = f"/edoc/{root}"
        if channel_type == "schedule":
            page = f"/schedule/{root}"
        results.append(
            SearchResult(
                href=page if parent_id is None else f"{page}#post-{post.id}",
                channel_name=channel_name,
                author_name=author_name,
                created_at=post.created_at,
                title=approval_title or (f"{post.title} ({number})" if number else post.title),
                snippet=snippet(post.body_md, query),
                is_reply=parent_id is not None,
            )
        )
    return results
