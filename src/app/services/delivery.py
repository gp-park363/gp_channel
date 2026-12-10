"""SSE로 보낼 내용을 수신자별로 만든다. 이벤트마다 권한을 새로 판정한다."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionLocal
from app.core.templating import render_text
from app.models import Channel, FlowItem, Post, User
from app.services.approvals import (
    my_references,
    my_reviews,
    my_turn,
    stalled_in_groups,
    unread_notices,
)
from app.services.dispatch import receiving_for
from app.services.edoc import badge_count as edoc_badge_count
from app.services.edoc import stalled as edoc_stalled
from app.services.edoc import waiting_count as edoc_waiting_count
from app.services.edoc_views import activity_marker as edoc_activity_marker
from app.services.events import event_row
from app.services.flow_views import flow_todo_count, rows_for, stalled_flows
from app.services.mail import activity_marker as mail_activity_marker
from app.services.mail import unread_count as mail_unread_count
from app.services.mentions import pending_acks
from app.services.navigation import build_navigation, unread_payload
from app.services.permissions import Authorizer, can_view_replies
from app.services.post_views import (
    REMOVED_HTML,
    build_views,
    can_view_any,
    pinned_views,
    timeline_template,
)
from app.services.realtime import Event
from app.services.suggest import activity_marker as suggest_activity_marker
from app.services.suggest import unread_count as suggest_unread_count
from app.services.task_inbox import inbox
from app.services.tasks import task_row

Message = tuple[str, str]


def signed_out(user: User | None, version: int | None) -> bool:
    """연결을 맺은 뒤 비활성이 되거나 모든 기기에서 로그아웃했으면 끊는다."""
    if user is None or not user.is_active:
        return True
    return version is not None and user.session_version != version


async def still_allowed(user_id: int, channel_id: int, version: int | None = None) -> bool:
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        channel = await session.get(Channel, channel_id)
        if signed_out(user, version) or channel is None:
            return False
        return (await Authorizer(session, user).access(channel)).can_enter


async def todo_count(user_id: int) -> int | None:
    """None이면 수신 자격을 잃은 것이므로 연결을 끊는다."""
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        if user is None or not user.is_active:
            return None
        authz = Authorizer(session, user)
        acks = await pending_acks(session, authz)
        stalled = await stalled_in_groups(session, await authz.managed_group_ids())
        receiving = await receiving_for(session, authz)
        turns = await my_turn(session, user_id)
        reviews = await my_reviews(session, user_id)
        notices = await unread_notices(session, user_id)
        references = await my_references(session, user_id)
        waiting = len(turns) + len(reviews) + len(notices) + len(stalled) + len(receiving)
        waiting += len(references)
        waiting += len(await stalled_flows(session, await authz.managed_group_ids()))
        waiting += await flow_todo_count(session, user_id)
        waiting += (await inbox(session, authz)).count
        waiting += await edoc_waiting_count(session, user_id)
        if await authz.is_edoc_manager():
            waiting += len(await edoc_stalled(session))
        return len(acks) + waiting


@dataclass(frozen=True)
class CountState:
    """개수 연결이 보내는 값. todo는 내 할 일 개수, unread는 채널·그룹별 새 글 수다.

    mail은 안 읽은 메일 수다(받은 메일함과 보낸 메일함).
    """

    todo: int
    unread: dict[str, dict[str, int]]
    watched: frozenset[int]
    mail: int = 0
    # 내가 볼 수 있는 메일·회신의 마지막 번호. 바뀌면 열린 메일 화면이 새 회신을 불러온다.
    mail_activity: int = 0
    # 안 읽은 건의 수와 건의 변화 표시(suggest_channel.md)
    suggest: int = 0
    suggest_activity: str = ""
    # 결재할 문서, 안 본 결과와 참조, 새 답글이 있는 문서 수(edoc_channel.md)
    edoc: int = 0
    # 결재 문서의 변화 표시. 바뀌면 열린 결재 화면을 새로 그린다.
    edoc_activity: str = ""


async def count_state(user_id: int, version: int | None = None) -> CountState | None:
    """None이면 수신 자격을 잃은 것이므로 연결을 끊는다."""
    todo = await todo_count(user_id)
    if todo is None:
        return None
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        if signed_out(user, version):
            return None
        authz = Authorizer(session, user)
        navigation = await build_navigation(authz)
        mail = await mail_unread_count(session, user_id)
        mail_activity = await mail_activity_marker(session, user_id)
        manager = await authz.is_suggest_manager()
        suggest = await suggest_unread_count(session, user_id, manager)
        suggest_activity = await suggest_activity_marker(session, user_id, manager)
        edoc = await edoc_badge_count(session, user_id)
        edoc_activity = await edoc_activity_marker(session, user_id)
    watched = frozenset(channel.id for item in navigation for channel in item.channels)
    return CountState(
        todo,
        unread_payload(navigation),
        watched,
        mail,
        mail_activity,
        suggest,
        suggest_activity,
        edoc,
        edoc_activity,
    )


async def messages_for(event: Event, user_id: int) -> list[Message] | None:
    """None이면 수신 자격을 잃은 것이므로 연결을 끊는다."""
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        channel = await session.get(Channel, event.channel_id)
        if user is None or not user.is_active or channel is None:
            return None
        authz = Authorizer(session, user)
        access = await authz.access(channel)
        if not access.can_enter:
            return None

        if event.kind == "pins":
            views = await pinned_views(session, authz, channel, access)
            return [(f"pins-{channel.id}", render_text("partials/pinned.html", views=views))]

        post = await session.get(Post, event.post_id)
        if post is None or post.channel_id != channel.id:
            return []
        parent = await session.get(Post, post.parent_post_id) if post.parent_post_id else None
        if not can_view_any(access, post, parent, user_id):
            return []

        (view,) = await build_views(session, [post], authz, channel, access, parent)
        # 소통 채널의 원글은 목록에 요약 행으로 있다.
        # 전체 카드는 쓰레드 원글 자리(root-번호)가 받는다.
        card = render_text(timeline_template(view), v=view)
        messages: list[Message] = []
        if channel.type == "flow":
            messages += await flow_row_messages(session, event, channel, parent or post)
        if channel.type == "task":
            messages += await task_row_messages(session, event, channel, parent or post, user_id)
        if view.is_deleted:
            # 지운 글은 화면에서 뺀다. 원글이면 열린 쓰레드도 브라우저가 닫는다.
            messages.append((f"post-{post.id}", REMOVED_HTML))
            if parent is None:
                messages.append((f"root-{post.id}", REMOVED_HTML))
        elif event.kind == "updated":
            messages.append((f"post-{post.id}", card))
            if parent is None and can_view_replies(access, post, user_id):
                root = render_text("partials/thread_root.html", root=view)
                messages.append((f"root-{post.id}", root))
        elif parent is None and channel.type in ("flow", "task"):
            pass  # 목록에는 행을 보냈다.
        else:
            # 작성자의 다른 탭도 받아야 하므로 보낸다. 같은 글이 겹치면 브라우저가 버린다.
            target = f"thread-{parent.id}" if parent else f"ch-{channel.id}"
            messages.append((target, card))
        if parent is not None:
            (parent_view,) = await build_views(session, [parent], authz, channel, access)
            messages.append(
                (f"post-{parent.id}", render_text(timeline_template(parent_view), v=parent_view))
            )
        return messages


async def flow_row_messages(
    session: AsyncSession, event: Event, channel: Channel, root: Post
) -> list[Message]:
    """워크플로우 목록은 글 카드가 아니라 행을 받는다."""
    item = await session.scalar(select(FlowItem).where(FlowItem.post_id == root.id))
    if item is None:
        return []
    (row,) = await rows_for(session, [(item, root, channel)])
    html = render_text("partials/flow_row.html", row=row)
    created = event.kind == "created" and event.post_id == root.id
    return [(f"ch-{channel.id}" if created else f"row-{root.id}", html)]


async def task_row_messages(
    session: AsyncSession,
    event: Event,
    channel: Channel,
    root: Post,
    user_id: int,
) -> list[Message]:
    """할 일 목록도 글 카드가 아니라 행을 받는다. 지운 할 일은 행을 뺀다."""
    if root.deleted_at is not None:
        return [(f"row-{root.id}", REMOVED_HTML)]
    row = await task_row(session, root, user_id)
    if row is None:
        # 일정은 목록에 없고 달력에만 보인다. 열려 있는 일정 행이 있으면 그 행만 바꾼다.
        found = await event_row(session, root, user_id)
        if found is None or (event.kind == "created" and event.post_id == root.id):
            return []
        return [(f"row-{root.id}", render_text("partials/event_row.html", row=found))]
    created = event.kind == "created" and event.post_id == root.id
    if created and row.path:
        # 하위 할 일은 최상위 목록에 붙이지 않는다. 상위의 진행률은 상위 행이 받는다.
        return []
    html = render_text("partials/task_row.html", row=row)
    return [(f"ch-{channel.id}" if created else f"row-{root.id}", html)]
