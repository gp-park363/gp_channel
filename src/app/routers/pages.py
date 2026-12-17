from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select

from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.deps import AuthzDep
from app.core.templating import templates
from app.models import TALK_VIEWS, Channel, Department, User, UserDepartment
from app.services.approvals import (
    my_drafts,
    my_handled,
    my_references,
    my_reviews,
    my_turn,
    stalled_in_groups,
    unread_notices,
)
from app.services.dispatch import receiving_for
from app.services.documents import document_rows
from app.services.edoc import box_rows as edoc_rows
from app.services.edoc import stalled as edoc_stalled
from app.services.flow_views import (
    flow_list,
    flow_notices,
    my_flow_handled,
    my_flow_registered,
    my_flow_returned,
    my_flow_turns,
    stalled_flows,
)
from app.services.mentions import pending_acks
from app.services.navigation import build_navigation
from app.services.permissions import ChannelAccess
from app.services.post_views import build_views, pinned_views, timeline_posts
from app.services.realtime import publish_counts
from app.services.task_inbox import inbox
from app.services.task_views import (
    VIEWS,
    board,
    calendar,
    channel_sources,
    parse_day,
    parse_month,
    pick_view,
)
from app.services.tasks import task_list
from app.services.unread import COUNTED_TYPES, mark_read

router = APIRouter(tags=["pages"], include_in_schema=False)


@router.get("/", response_class=HTMLResponse)
async def home(request: Request, authz: AuthzDep) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            "root_tab": True,
        },
    )


@router.get("/todo", response_class=HTMLResponse)
async def todo(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    items = []
    for item in await pending_acks(session, authz):
        (view,) = await build_views(
            session, [item.post], authz, item.channel, item.access, item.parent
        )
        items.append((item.channel, view))
    return templates.TemplateResponse(
        request,
        "todo.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "todo",
            "root_tab": True,
            "items": items,
            "stalled": await stalled_in_groups(session, await authz.managed_group_ids()),
            "turns": await my_turn(session, authz.user.id),
            "receiving": await receiving_for(session, authz),
            "reviews": await my_reviews(session, authz.user.id),
            "references": await my_references(session, authz.user.id),
            "notices": await unread_notices(session, authz.user.id),
            "drafts": await my_drafts(session, authz.user.id),
            "handled": await my_handled(session, authz.user.id),
            "flow_stalled": await stalled_flows(session, await authz.managed_group_ids()),
            "flow_turns": await my_flow_turns(session, authz.user.id),
            "flow_returned": await my_flow_returned(session, authz.user.id),
            "flow_notices": await flow_notices(session, authz.user.id),
            "flow_registered": await my_flow_registered(session, authz.user.id),
            "flow_handled": await my_flow_handled(session, authz.user.id),
            "task_inbox": await inbox(session, authz),
            "edoc_turns": (await edoc_rows(session, "turn", authz.user.id))[0],
            "edoc_receives": (await edoc_rows(session, "to_receive", authz.user.id))[0],
            "edoc_returned": (await edoc_rows(session, "returned", authz.user.id))[0],
            "edoc_handled": (await edoc_rows(session, "handled", authz.user.id))[0],
            "edoc_results": (await edoc_rows(session, "result", authz.user.id))[0],
            "edoc_references": (await edoc_rows(session, "unread_reference", authz.user.id))[0],
            "edoc_stalled": await edoc_stalled(session) if await authz.is_edoc_manager() else [],
            "approval_closed": "approval" in get_settings().disabled_channel_types,
        },
    )


@router.get("/more", response_class=HTMLResponse)
async def more(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    departments = await session.scalars(
        select(Department.name)
        .join(UserDepartment, UserDepartment.department_id == Department.id)
        .where(UserDepartment.user_id == authz.user.id)
        .order_by(UserDepartment.is_primary.desc(), Department.name)
    )
    return templates.TemplateResponse(
        request,
        "more.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "more",
            "root_tab": True,
            "departments": list(departments),
            "is_edoc_manager": await authz.is_edoc_manager(),
            "manages_groups": bool(await authz.managed_group_ids()),
        },
    )


@router.get("/channels/{channel_id}", response_class=HTMLResponse)
async def channel_page(
    request: Request,
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    thread: Annotated[int | None, Query()] = None,
) -> HTMLResponse:
    channel = await session.get(Channel, channel_id)
    access = await authz.access(channel) if channel else None
    if channel is None or access is None or not access.can_enter:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "채널을 찾을 수 없습니다.")
    flows = channel.type == "flow"
    tasks = channel.type == "task"
    posts, has_more = (
        ([], False)
        if flows or tasks
        else await timeline_posts(session, channel, access, authz.user.id)
    )
    if counts_unread(channel, access):
        await mark_read(session, authz.user.id, channel.id)
        await session.commit()
    navigation = await build_navigation(authz)
    return templates.TemplateResponse(
        request,
        "shell.html",
        {
            "user": authz.user,
            "navigation": navigation,
            "active_tab": "home",
            "channel": channel,
            "current_group": next(
                (item for item in navigation if item.group.id == channel.group_id), None
            ),
            "access": access,
            "views": await build_views(session, posts, authz, channel, access),
            "pinned": await pinned_views(session, authz, channel, access),
            "has_more": has_more,
            "is_manager": await authz.is_manager(channel),
            "can_post": access.write and channel.type == "talk",
            # 글 주소(/posts/번호)로 들어오면 그 글의 쓰레드를 열어 둔다.
            # 볼 수 없는 글이면 쓰레드 요청이 404로 끝난다.
            "open_thread": thread if channel.type == "talk" else None,
            "documents": await document_rows(session, channel, access, authz.user.id)
            if channel.type == "doc"
            else [],
            "listing": await flow_list(session, channel, access, authz.user.id) if flows else None,
            **(
                await task_screen(request, session, channel, access, authz.user.id) if tasks else {}
            ),
        },
    )


def counts_unread(channel: Channel, access: ChannelAccess) -> bool:
    return access.read and channel.type in COUNTED_TYPES


@router.post("/account/talk-view")
async def save_talk_view(
    session: SessionDep, authz: AuthzDep, view: Annotated[str, Form(max_length=10)]
) -> Response:
    """소통 채널을 보는 방식. 사람마다 저장해 실시간으로 받는 글도 같은 모양이 된다."""
    if view not in TALK_VIEWS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "기본과 리스트 중에서 골라 주세요.")
    user = await session.get(User, authz.user.id)
    user.talk_view = None if view == "card" else view
    await session.commit()
    return Response(headers={"HX-Refresh": "true"})


@router.post("/channels/{channel_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def read_channel(channel_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """채널을 보고 있는 동안 들어온 새 글을 읽은 것으로 한다. 개수 연결이 다시 센다."""
    channel = await session.get(Channel, channel_id)
    access = await authz.access(channel) if channel else None
    if channel is None or access is None or not access.can_enter:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "채널을 찾을 수 없습니다.")
    if counts_unread(channel, access):
        await mark_read(session, authz.user.id, channel.id)
        await publish_counts(session, {authz.user.id})
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def task_screen(
    request: Request, session, channel: Channel, access: ChannelAccess, user_id: int
) -> dict[str, object]:
    """할 일 채널은 목록·보드·달력 중 고른 보기 하나를 그린다(9절)."""
    view = pick_view(request.query_params.get("view"), channel)
    found: dict[str, object] = {"task_view": view, "task_views": VIEWS, "tasks": None}
    if view == "board":
        mine = request.query_params.get("mine") == "true"
        found["board"] = await board(session, channel, access, user_id, mine)
    elif view == "calendar":
        # 할 일 화면의 되돌아가기(back)가 보던 달과 주로 돌아온다.
        month = parse_month(request.query_params.get("month"))
        week = parse_day(request.query_params.get("week"))
        mode = request.query_params.get("mode", "month")
        sources = channel_sources(channel, access, user_id)
        found["calendar"] = await calendar(session, sources, month, week, mode)
    else:
        found["tasks"] = await task_list(session, channel, access, user_id)
    return found
