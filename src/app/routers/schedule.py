"""할 일·일정 채널의 일정. 올리기, 고치기, 취소, 참석 응답(task_channel.md 8절)."""

import json
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionDep
from app.core.deps import AuthzDep, current_user
from app.core.templating import fragment, templates
from app.models import EVENT_RESPONSES, Channel, Post
from app.routers.posts import (
    Body,
    Files,
    apply_mentions,
    channel_access,
    check_upload_size,
    not_found,
    post_context,
    store_attachments,
)
from app.services import events as engine
from app.services.approvals import people_rows
from app.services.events import EventDoc
from app.services.navigation import build_navigation
from app.services.permissions import Authorizer, ChannelAccess, can_view_replies
from app.services.post_views import build_views
from app.services.realtime import Event, publish, publish_counts
from app.services.tasks import MAX_TITLE, TaskError, change_lines, expand_people

router = APIRouter(tags=["schedule"], include_in_schema=False, dependencies=[Depends(current_user)])

Title = Annotated[str, Form(max_length=MAX_TITLE * 2)]
Day = Annotated[str, Form(max_length=10)]
Hour = Annotated[str, Form(max_length=8)]
Location = Annotated[str, Form(max_length=engine.MAX_LOCATION * 2)]
# 사람 번호나 @소속("d번호"). 소속은 채널을 읽을 수 있는 소속원으로 펼친다.
People = Annotated[list[str] | None, Form()]
AllDay = Annotated[bool, Form()]


def failed(error: TaskError) -> HTTPException:
    if error.forbidden:
        return HTTPException(status.HTTP_403_FORBIDDEN, str(error))
    code = status.HTTP_409_CONFLICT if error.stale else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, str(error))


async def writable_channel(session: AsyncSession, authz: Authorizer, channel_id: int) -> Channel:
    channel, access = await channel_access(session, authz, channel_id)
    if channel.type != "task":
        raise not_found()
    if not access.write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "쓰기 권한이 없습니다.")
    return channel


async def open_event(
    session: AsyncSession, authz: Authorizer, post_id: int, *, lock: bool = False
) -> tuple[EventDoc, ChannelAccess]:
    post, parent, channel, access = await post_context(session, authz, post_id, lock=lock)
    if parent is not None or channel.type != "task" or post.deleted_at is not None:
        raise not_found()
    doc = await engine.load_event(session, post, channel, lock=lock)
    if doc is None:
        raise not_found()
    return doc, access


MODAL_TARGET = "task-modal-body"


def in_modal(request: Request) -> bool:
    """채널 화면의 팝업(task-modal)에 그릴 입력 화면을 달라는 요청이다."""
    return request.headers.get("HX-Target") == MODAL_TARGET


def finished(request: Request, post_id: int, *, created: bool = False) -> Response:
    """채널 화면(펼친 상세, 팝업)에서 보낸 것이면 옮기지 않고 알린다. 화면이 상세를 다시 그린다.
    할 일·일정 화면에서 보낸 것이면 그 화면을 다시 연다. 되돌아갈 곳(back)은 그대로 둔다."""
    current = urlsplit(request.headers.get("HX-Current-URL", ""))
    if current.path.startswith("/channels/"):
        saved = {"task-saved": {"id": post_id, "created": created}}
        return Response(headers={"HX-Trigger": json.dumps(saved)})
    target = f"/tasks/{post_id}"
    if current.path == target and current.query:
        target = f"{target}?{current.query}"
    return Response(headers={"HX-Redirect": target})


BACK_LABELS = {"board": "보드", "calendar": "달력"}


def back_link(request: Request, channel: Channel) -> tuple[str, str] | None:
    """보드·달력에서 연 할 일·일정은 그 보기로 되돌아간다. 같은 채널 화면 주소만 받는다."""
    back = request.query_params.get("back", "")
    parts = urlsplit(back)
    if parts.scheme or parts.netloc or parts.path != f"/channels/{channel.id}":
        return None
    view = parse_qs(parts.query).get("view", [""])[0]
    if view not in BACK_LABELS:
        return None
    return back, f"{channel.name} {BACK_LABELS[view]}"


async def done(
    request: Request, session: AsyncSession, doc: EventDoc, actor_id: int, changed: set[int]
) -> Response:
    await publish(session, Event("updated", doc.channel.id, doc.post.id, actor_id))
    await publish_counts(session, changed | {actor_id})
    await session.commit()
    return finished(request, doc.post.id)


async def form_page(
    request: Request,
    authz: Authorizer,
    session: AsyncSession,
    channel: Channel,
    doc: EventDoc | None,
) -> HTMLResponse:
    people = list(doc.attendees) if doc else [authz.user.id]
    return templates.TemplateResponse(
        request,
        "partials/task_modal.html" if in_modal(request) else "event_form.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            "channel": channel,
            "doc": doc,
            "values": engine.form_values(doc.event) if doc else {},
            "attendees": await people_rows(session, people),
            "max_attendees": engine.MAX_ATTENDEES,
            "people_url": f"/channels/{channel.id}/task-people",
            "form": "partials/event_form_body.html",
            "heading": "일정 고치기" if doc else "새 일정",
        },
    )


@router.get("/channels/{channel_id}/events/new", response_class=HTMLResponse)
async def new_event(
    request: Request, channel_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    channel = await writable_channel(session, authz, channel_id)
    return await form_page(request, authz, session, channel, None)


@router.post("/channels/{channel_id}/events", dependencies=[Depends(check_upload_size)])
async def create_event(
    request: Request,
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Title,
    start_date: Day,
    body: Body = "",
    start_time: Hour = "",
    end_date: Day = "",
    end_time: Hour = "",
    all_day: AllDay = False,
    location: Location = "",
    attendees: People = None,
    files: Files = None,
) -> Response:
    channel = await writable_channel(session, authz, channel_id)
    channel_of = channel
    try:
        doc = await engine.create_event(
            session,
            channel,
            authz.user,
            title=title,
            body=body,
            period=(start_date, start_time, end_date, end_time, all_day),
            location=location,
            attendees=await expand_people(session, channel_of, attendees or []),
        )
    except TaskError as error:
        raise failed(error) from error
    await apply_mentions(session, doc.post, None, channel)
    await store_attachments(session, doc.post, files or [])
    await publish(session, Event("created", channel.id, doc.post.id, authz.user.id))
    await publish_counts(session, set(doc.attendees) | {authz.user.id})
    await session.commit()
    return finished(request, doc.post.id, created=True)


async def event_context(
    session: AsyncSession, authz: Authorizer, doc: EventDoc, access: ChannelAccess
) -> dict:
    """일정 화면과 채널 목록에서 펼친 상세가 함께 쓴다."""
    (view,) = await build_views(session, [doc.post], authz, doc.channel, access)
    user_id = authz.user.id
    author = (await engine.names(session, {doc.post.author_id})).get(doc.post.author_id, "")
    return {
        "channel": doc.channel,
        "v": view,
        "doc": doc,
        "period": engine.period_text(doc.event),
        "author_name": author,
        "attendee_rows": await engine.attendee_rows(session, doc),
        "row": (await engine.build_event_rows(session, [(doc.event, doc.post)], user_id))[0],
        "responses": EVENT_RESPONSES,
        "mine": doc.attendees.get(user_id),
        "can_respond": doc.may_respond(user_id),
        "can_edit": doc.may_edit(user_id),
        "show_thread": can_view_replies(access, doc.post, user_id),
        "changes": await change_lines(session, doc.post.id)
        if can_view_replies(access, doc.post, user_id)
        else None,
    }


async def event_page(
    request: Request, session: AsyncSession, authz: Authorizer, post: Post
) -> HTMLResponse:
    """할 일·일정 화면(/tasks/{글})이 일정이면 이 화면을 그린다."""
    doc, access = await open_event(session, authz, post.id)
    return templates.TemplateResponse(
        request,
        "event.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            **await event_context(session, authz, doc, access),
            "back": back_link(request, doc.channel),
            "live_channel": (await authz.access(doc.channel)).can_enter,
        },
    )


async def event_detail(session: AsyncSession, authz: Authorizer, post_id: int) -> HTMLResponse:
    doc, access = await open_event(session, authz, post_id)
    context = await event_context(session, authz, doc, access)
    return fragment("partials/task_inline.html", detail="partials/event_detail.html", **context)


@router.post("/events/{post_id}/response")
async def respond(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    answer: Annotated[str, Form(max_length=10)],
) -> Response:
    doc, _ = await open_event(session, authz, post_id, lock=True)
    try:
        await engine.respond(session, doc, authz.user, answer)
    except TaskError as error:
        raise failed(error) from error
    return await done(request, session, doc, authz.user.id, set())


@router.post("/events/{post_id}/cancel")
async def cancel(request: Request, post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    doc, _ = await open_event(session, authz, post_id, lock=True)
    try:
        await engine.cancel_event(session, doc, authz.user)
    except TaskError as error:
        raise failed(error) from error
    return await done(request, session, doc, authz.user.id, set(doc.attendees))


@router.get("/events/{post_id}/edit", response_class=HTMLResponse)
async def edit_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    doc, _ = await open_event(session, authz, post_id)
    if not doc.may_edit(authz.user.id):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "작성자만, 지나거나 취소하지 않은 일정을 고칠 수 있습니다."
        )
    return await form_page(request, authz, session, doc.channel, doc)


@router.post("/events/{post_id}/edit")
async def edit_event(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Title,
    start_date: Day,
    body: Body = "",
    start_time: Hour = "",
    end_date: Day = "",
    end_time: Hour = "",
    all_day: AllDay = False,
    location: Location = "",
    attendees: People = None,
) -> Response:
    doc, _ = await open_event(session, authz, post_id, lock=True)
    before = set(doc.attendees)
    channel_of = doc.channel
    try:
        body_changed, _notify = await engine.edit_event(
            session,
            doc,
            authz.user,
            title=title,
            body=body,
            period=(start_date, start_time, end_date, end_time, all_day),
            location=location,
            attendees=await expand_people(session, channel_of, attendees or []),
        )
    except TaskError as error:
        raise failed(error) from error
    if body_changed:
        await apply_mentions(session, doc.post, None, doc.channel)
    return await done(request, session, doc, authz.user.id, before | set(doc.attendees))
