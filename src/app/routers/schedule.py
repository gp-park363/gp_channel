"""일정 메뉴. 내 일정과 할 일을 한 달력에 모아 보고, 개인 일정을 올리고 고친다(task_channel.md 8절).

일정은 시스템 그룹의 일정 채널에 두고 올린 사람과 참석자만 본다. 할 일 채널에는 일정이 없다.
"""

import json
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionDep
from app.core.deps import AuthzDep, current_user
from app.core.templating import fragment, templates
from app.models import EVENT_RESPONSES, Channel
from app.routers.posts import (
    Body,
    Files,
    apply_mentions,
    check_upload_size,
    not_found,
    post_context,
    store_attachments,
)
from app.services import events as engine
from app.services import task_views as views
from app.services.approvals import people_rows, search_people
from app.services.events import EventDoc
from app.services.navigation import build_navigation
from app.services.permissions import Authorizer, ChannelAccess, can_view_replies
from app.services.post_views import build_views
from app.services.realtime import Event, publish, publish_counts
from app.services.task_inbox import readable_channels
from app.services.tasks import MAX_TITLE, TaskError, change_lines, department_rows, expand_people

router = APIRouter(tags=["schedule"], include_in_schema=False, dependencies=[Depends(current_user)])

Title = Annotated[str, Form(max_length=MAX_TITLE * 2)]
Day = Annotated[str, Form(max_length=10)]
Hour = Annotated[str, Form(max_length=8)]
Location = Annotated[str, Form(max_length=engine.MAX_LOCATION * 2)]
# 사람 번호나 @소속("d번호"). 소속은 활성 소속원으로 펼친다.
People = Annotated[list[str] | None, Form()]
AllDay = Annotated[bool, Form()]
Search = Annotated[str, Query(max_length=100)]


def failed(error: TaskError) -> HTTPException:
    if error.forbidden:
        return HTTPException(status.HTTP_403_FORBIDDEN, str(error))
    code = status.HTTP_409_CONFLICT if error.stale else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, str(error))


async def open_event(
    session: AsyncSession, authz: Authorizer, post_id: int, *, lock: bool = False
) -> tuple[EventDoc, ChannelAccess]:
    post, parent, channel, access = await post_context(session, authz, post_id, lock=lock)
    if parent is not None or channel.type != "schedule" or post.deleted_at is not None:
        raise not_found()
    doc = await engine.load_event(session, post, channel, lock=lock)
    if doc is None:
        raise not_found()
    return doc, access


MODAL_TARGET = "task-modal-body"


def in_modal(request: Request) -> bool:
    """화면의 팝업(task-modal)에 그릴 입력 화면을 달라는 요청이다."""
    return request.headers.get("HX-Target") == MODAL_TARGET


def finished(
    request: Request, post_id: int, *, created: bool = False, page: str = "tasks"
) -> Response:
    """채널 화면(펼친 상세, 팝업)에서 보낸 것이면 옮기지 않고 알린다. 화면이 상세를 다시 그린다.
    일정 달력에서 보낸 것이면 달력을 다시 그린다. 할 일·일정 화면에서 보낸 것이면 그 화면을
    다시 연다. 되돌아갈 곳(back)은 그대로 둔다."""
    current = urlsplit(request.headers.get("HX-Current-URL", ""))
    if current.path.startswith("/channels/"):
        saved = {"task-saved": {"id": post_id, "created": created}}
        return Response(headers={"HX-Trigger": json.dumps(saved)})
    if current.path == "/schedule":
        return Response(headers={"HX-Refresh": "true"})
    target = f"/{page}/{post_id}"
    if current.path == target and current.query:
        target = f"{target}?{current.query}"
    return Response(headers={"HX-Redirect": target})


BACK_LABELS = {"board": "보드", "calendar": "달력"}


def back_link(request: Request, channel: Channel | None) -> tuple[str, str] | None:
    """보드·달력에서 연 할 일은 그 보기로, 일정 달력에서 연 할 일·일정은 일정 달력으로 되돌아간다.
    같은 채널 화면과 일정 화면 주소만 받는다."""
    back = request.query_params.get("back", "")
    parts = urlsplit(back)
    if parts.scheme or parts.netloc:
        return None
    if parts.path == "/schedule":
        return back, "일정"
    if channel is None or parts.path != f"/channels/{channel.id}":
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
    return finished(request, doc.post.id, page="schedule")


async def shell(authz: Authorizer) -> dict:
    return {
        "user": authz.user,
        "navigation": await build_navigation(authz),
        "active_tab": "schedule",
        "root_tab": True,
    }


# 달력

CALENDAR = {
    "calendar_base": "/schedule/calendar",
    "calendar_page": "/schedule",
    "with_events": True,
}


async def my_sources(session: AsyncSession, authz: Authorizer) -> views.Sources:
    channels = await readable_channels(session, authz)
    return views.my_sources(authz.user.id, list(channels))


async def month_calendar(
    session: AsyncSession, authz: Authorizer, month: str, week: str, mode: str
) -> views.Calendar:
    picked = views.parse_day(week)
    return await views.calendar(
        session,
        await my_sources(session, authz),
        picked.replace(day=1) if picked and not month else views.parse_month(month),
        picked,
        mode,
    )


Month = Annotated[str, Query(max_length=7)]
Week = Annotated[str, Query(max_length=10)]
Mode = Annotated[str, Query(max_length=10)]


@router.get("/schedule", response_class=HTMLResponse)
async def schedule_page(
    request: Request,
    session: SessionDep,
    authz: AuthzDep,
    month: Month = "",
    week: Week = "",
    mode: Mode = "month",
) -> HTMLResponse:
    """내 일정과 내가 책임자·담당자인 할 일을 한 달력에 모아 본다."""
    return templates.TemplateResponse(
        request,
        "schedule.html",
        {
            **await shell(authz),
            **CALENDAR,
            "calendar": await month_calendar(session, authz, month, week, mode),
        },
    )


@router.get("/schedule/calendar", response_class=HTMLResponse)
async def schedule_calendar(
    session: SessionDep,
    authz: AuthzDep,
    month: Month = "",
    week: Week = "",
    mode: Mode = "month",
) -> HTMLResponse:
    data = await month_calendar(session, authz, month, week, mode)
    return fragment("partials/task_calendar.html", calendar=data, **CALENDAR)


@router.get("/schedule/calendar/day", response_class=HTMLResponse)
async def schedule_day(
    session: SessionDep,
    authz: AuthzDep,
    day: Annotated[str, Query(alias="date", max_length=10)],
) -> HTMLResponse:
    picked = views.parse_day(day)
    if picked is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "날짜 형식이 맞지 않습니다.")
    data = await views.one_day(session, await my_sources(session, authz), picked)
    return fragment("partials/task_day.html", day=data, **CALENDAR)


@router.get("/schedule/people")
async def schedule_people(
    session: SessionDep, authz: AuthzDep, q: Search = "", groups: Annotated[bool, Query()] = False
) -> list[dict[str, object]]:
    """참석자로 고를 수 있는 사람. 활성 사용자 누구나다."""
    found = await search_people(session, q)
    if groups and q.strip():
        found += await department_rows(session, q)
    return found


# 일정 올리기·고치기


async def form_page(
    request: Request, authz: Authorizer, session: AsyncSession, doc: EventDoc | None
) -> HTMLResponse:
    people = list(doc.attendees) if doc else [authz.user.id]
    return templates.TemplateResponse(
        request,
        "partials/task_modal.html" if in_modal(request) else "event_form.html",
        {
            **await shell(authz),
            "doc": doc,
            "values": engine.form_values(doc.event) if doc else {},
            "attendees": await people_rows(session, people),
            "max_attendees": engine.MAX_ATTENDEES,
            "people_url": "/schedule/people",
            "form": "partials/event_form_body.html",
            "heading": "일정 고치기" if doc else "새 일정",
        },
    )


@router.get("/schedule/new", response_class=HTMLResponse)
async def new_event(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    return await form_page(request, authz, session, None)


@router.post("/schedule", dependencies=[Depends(check_upload_size)])
async def create_event(
    request: Request,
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
    try:
        doc = await engine.create_event(
            session,
            authz.user,
            title=title,
            body=body,
            period=(start_date, start_time, end_date, end_time, all_day),
            location=location,
            attendees=await expand_people(session, None, attendees or []),
        )
    except TaskError as error:
        raise failed(error) from error
    await apply_mentions(session, doc.post, None, doc.channel)
    await store_attachments(session, doc.post, files or [])
    await publish(session, Event("created", doc.channel.id, doc.post.id, authz.user.id))
    await publish_counts(session, set(doc.attendees) | {authz.user.id})
    await session.commit()
    return finished(request, doc.post.id, created=True, page="schedule")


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


@router.get("/schedule/{post_id}", response_class=HTMLResponse)
async def event_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    doc, access = await open_event(session, authz, post_id)
    return templates.TemplateResponse(
        request,
        "event.html",
        {
            **await shell(authz),
            **await event_context(session, authz, doc, access),
            "back": back_link(request, None) or ("/schedule", "일정"),
        },
    )


def event_address(post_id: int, query: str = "") -> RedirectResponse:
    """예전 주소(/tasks/{글})로 연 일정은 일정 화면으로 옮긴다."""
    return RedirectResponse(f"/schedule/{post_id}" + (f"?{query}" if query else ""), 303)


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
    return await form_page(request, authz, session, doc)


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
    try:
        body_changed, _notify = await engine.edit_event(
            session,
            doc,
            authz.user,
            title=title,
            body=body,
            period=(start_date, start_time, end_date, end_time, all_day),
            location=location,
            attendees=await expand_people(session, None, attendees or []),
        )
    except TaskError as error:
        raise failed(error) from error
    if body_changed:
        await apply_mentions(session, doc.post, None, doc.channel)
    return await done(request, session, doc, authz.user.id, before | set(doc.attendees))
