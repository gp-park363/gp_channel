"""할 일 채널의 할 일. 올리기, 상태, 책임자·담당자, 고치기, 옮기기, 목록."""

from collections.abc import Iterable
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.deps import AuthzDep, CurrentUser, current_user
from app.core.templating import fragment, templates
from app.models import Channel, Post, ScheduleEvent, TaskApprovalTarget
from app.routers.posts import (
    Body,
    Files,
    apply_mentions,
    channel_access,
    check_upload_size,
    current_files,
    not_found,
    post_context,
    store_attachments,
)
from app.routers.schedule import back_link, event_address, finished, in_modal
from app.routers.spaces import REFRESH, managed_channel
from app.services import task_approvals as linking
from app.services import task_views as views
from app.services import tasks as engine
from app.services.approvals import people_rows, search_people
from app.services.audit import record_audit
from app.services.navigation import build_navigation
from app.services.permissions import Authorizer, ChannelAccess, can_view_replies
from app.services.post_views import build_views
from app.services.realtime import Event, publish, publish_counts
from app.services.tasks import STATUS_LABELS, TaskDoc, TaskError

router = APIRouter(tags=["tasks"], include_in_schema=False, dependencies=[Depends(current_user)])

Title = Annotated[str, Form(max_length=engine.MAX_TITLE * 2)]
DueDate = Annotated[str, Form(max_length=10)]
DueTime = Annotated[str, Form(max_length=8)]
People = Annotated[list[int] | None, Form()]
# 사람 번호나 @소속("d번호"). 소속은 채널을 읽을 수 있는 소속원으로 펼친다.
Picks = Annotated[list[str] | None, Form()]
Note = Annotated[str, Form(max_length=engine.MAX_NOTE)]
Search = Annotated[str, Query(max_length=100)]


def failed(error: TaskError) -> HTTPException:
    if error.forbidden:
        return HTTPException(status.HTTP_403_FORBIDDEN, str(error))
    code = status.HTTP_409_CONFLICT if error.stale else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, str(error))


async def task_channel(
    session: AsyncSession, authz: Authorizer, channel_id: int
) -> tuple[Channel, ChannelAccess]:
    channel, access = await channel_access(session, authz, channel_id)
    if channel.type != "task":
        raise not_found()
    return channel, access


async def writable_channel(session: AsyncSession, authz: Authorizer, channel_id: int) -> Channel:
    channel, access = await task_channel(session, authz, channel_id)
    if not access.write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "쓰기 권한이 없습니다.")
    return channel


async def open_doc(
    session: AsyncSession, authz: Authorizer, post_id: int, *, lock: bool = False
) -> tuple[TaskDoc, ChannelAccess]:
    """글을 먼저 잠근다. 같은 할 일을 두 사람이 동시에 바꿔도 하나씩 처리한다."""
    post, parent, channel, access = await post_context(session, authz, post_id, lock=lock)
    if parent is not None or channel.type != "task" or post.deleted_at is not None:
        raise not_found()
    doc = await engine.load_doc(session, post, channel, lock=lock)
    if doc is None:
        raise not_found()
    return doc, access


async def respond(
    request: Request,
    session: AsyncSession,
    doc: TaskDoc,
    actor_id: int,
    changed: set[int],
    touched: Iterable[int] = (),
) -> Response:
    """touched는 함께 바뀐 다른 할 일이다. 바로 위 할 일은 진행률이 바뀌므로 늘 다시 알린다."""
    others = {*touched, *([doc.parent.post_id] if doc.parent else [])} - {doc.post.id}
    for post_id in [doc.post.id, *sorted(others)]:
        await publish(session, Event("updated", doc.channel.id, post_id, actor_id))
    await publish_counts(session, changed | doc.people | {actor_id})
    await session.commit()
    return finished(request, doc.post.id)


# 올리기

FORM = {"form": "partials/task_form_body.html"}


def form_template(request: Request) -> str:
    """채널 화면에서는 팝업 안에 입력 칸만 그린다. 주소로 열면 전체 화면이다."""
    return "partials/task_modal.html" if in_modal(request) else "task_form.html"


@router.get("/channels/{channel_id}/tasks/new", response_class=HTMLResponse)
async def new_task(
    request: Request, channel_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    channel = await writable_channel(session, authz, channel_id)
    me = await people_rows(session, [authz.user.id])
    return templates.TemplateResponse(
        request,
        form_template(request),
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            **FORM,
            "heading": "새 할 일",
            "channel": channel,
            "doc": None,
            "owner": me,
            "assignees": me,
            "max_assignees": engine.MAX_ASSIGNEES,
            "people_url": f"/channels/{channel.id}/task-people",
        },
    )


@router.post("/channels/{channel_id}/tasks", dependencies=[Depends(check_upload_size)])
async def create_task(
    request: Request,
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Title,
    body: Body = "",
    owner: Annotated[list[int] | None, Form()] = None,
    assignees: Picks = None,
    due_date: DueDate = "",
    due_time: DueTime = "",
    start_date: DueDate = "",
    files: Files = None,
) -> Response:
    channel = await writable_channel(session, authz, channel_id)
    return await save_new(
        request,
        session,
        authz,
        channel,
        None,
        title,
        body,
        owner,
        assignees,
        due_date,
        due_time,
        files,
        start_date=start_date,
    )


async def save_new(
    request: Request,
    session: AsyncSession,
    authz: Authorizer,
    channel: Channel,
    parent: TaskDoc | None,
    title: str,
    body: str,
    owner: list[int] | None,
    assignees: list[str] | None,
    due_date: str,
    due_time: str,
    files: list | None,
    *,
    start_date: str = "",
) -> Response:
    if len(owner or []) != 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "책임자를 한 명 지정해 주세요.")
    try:
        doc = await engine.create_task(
            session,
            channel,
            authz.user,
            title=title,
            body=body,
            owner_id=owner[0],
            assignees=await engine.expand_people(session, channel, assignees or []),
            due_date=due_date,
            due_time=due_time,
            parent=parent,
            start_date=start_date,
        )
    except TaskError as error:
        raise failed(error) from error
    await apply_mentions(session, doc.post, None, channel)
    await store_attachments(session, doc.post, files or [])
    await publish(session, Event("created", channel.id, doc.post.id, authz.user.id))
    for row in doc.ancestors:
        # 진행률과, 완료였다면 다시 진행 중이 된 상태를 목록에 알린다.
        await publish(session, Event("updated", channel.id, row.post_id, authz.user.id))
    await publish_counts(session, doc.people | {authz.user.id})
    await session.commit()
    return finished(request, doc.post.id, created=True)


@router.get("/tasks/{post_id}/subtasks/new", response_class=HTMLResponse)
async def new_subtask(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    parent, access = await open_doc(session, authz, post_id)
    await check_add_child(parent, authz, access)
    me = await people_rows(session, [authz.user.id])
    return templates.TemplateResponse(
        request,
        form_template(request),
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            **FORM,
            "heading": "새 하위 할 일",
            "channel": parent.channel,
            "doc": None,
            "parent": parent,
            "parent_due": engine.due_text(parent.task.due_date, parent.task.due_time)
            if parent.task.due_date
            else "",
            "owner": me,
            "assignees": me,
            "max_assignees": engine.MAX_ASSIGNEES,
            "people_url": f"/channels/{parent.channel.id}/task-people",
        },
    )


@router.post("/tasks/{post_id}/subtasks", dependencies=[Depends(check_upload_size)])
async def create_subtask(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Title,
    body: Body = "",
    owner: Annotated[list[int] | None, Form()] = None,
    assignees: Picks = None,
    due_date: DueDate = "",
    due_time: DueTime = "",
    start_date: DueDate = "",
    files: Files = None,
) -> Response:
    """상위를 잠가 두고 만든다. 상위 완료와 하위 추가가 엇갈리지 않는다."""
    parent, access = await open_doc(session, authz, post_id, lock=True)
    await check_add_child(parent, authz, access)
    return await save_new(
        request,
        session,
        authz,
        parent.channel,
        parent,
        title,
        body,
        owner,
        assignees,
        due_date,
        due_time,
        files,
        start_date=start_date,
    )


async def check_add_child(parent: TaskDoc, authz: Authorizer, access: ChannelAccess) -> None:
    """채널 쓰기 권한자와, 쓰기 권한이 없어도 상위의 책임자·담당자는 하위를 만든다."""
    if not engine.may_add_child(parent, authz.user.id, access.write):
        if parent.task.depth >= engine.MAX_DEPTH:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"하위 할 일은 최상위를 포함해 {engine.MAX_DEPTH}단계까지 둡니다.",
            )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "하위 할 일을 만들 수 없습니다.")
    if parent.task.status == "canceled":
        raise HTTPException(
            status.HTTP_409_CONFLICT, "취소한 할 일에는 하위 할 일을 더할 수 없습니다."
        )


@router.get("/channels/{channel_id}/task-people")
async def task_people(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    q: Search = "",
    groups: Annotated[bool, Query()] = False,
) -> list[dict[str, object]]:
    """책임자·담당자로 고를 수 있는 사람. 채널을 읽을 수 있는 활성 사용자다."""
    channel, _ = await task_channel(session, authz, channel_id)
    found = await search_people(session, q, within=await engine.channel_readers(session, channel))
    if groups and q.strip():
        found += await engine.department_rows(session, q)
    return found


# 목록


@router.get("/channels/{channel_id}/tasks", response_class=HTMLResponse)
async def task_rows(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    tab: Annotated[str, Query(max_length=20)] = "open",
    page: Annotated[int, Query(ge=1, le=10_000)] = 1,
) -> HTMLResponse:
    channel, access = await task_channel(session, authz, channel_id)
    listing = await engine.task_list(session, channel, access, authz.user.id, tab, page)
    return fragment("partials/task_list.html", channel=channel, tasks=listing)


# 할 일 화면


async def task_context(
    session: AsyncSession, authz: Authorizer, doc: TaskDoc, access: ChannelAccess
) -> dict:
    """할 일 화면과 채널 목록에서 펼친 상세가 함께 쓴다."""
    (view,) = await build_views(session, [doc.post], authz, doc.channel, access)
    is_manager = await authz.is_manager(doc.channel)
    found = await engine.names(session, {doc.task.owner_id, doc.post.author_id})
    user_id = authz.user.id
    return {
        "channel": doc.channel,
        "v": view,
        "task": doc.task,
        "status_label": STATUS_LABELS[doc.task.status],
        "owner_name": found.get(doc.task.owner_id, ""),
        "assignee_rows": await people_rows(session, doc.assignees),
        "owner_rows": await people_rows(session, [doc.task.owner_id]),
        "due": engine.due_text(doc.task.due_date, doc.task.due_time),
        "start": engine.day_text(doc.task.start_date),
        "overdue": engine.is_overdue(doc.task),
        "requested_name": (await engine.names(session, {doc.task.requested_by})).get(
            doc.task.requested_by, ""
        )
        if doc.task.requested_by
        else "",
        "actions": engine.available_actions(doc, user_id, is_manager),
        "path": await engine.ancestor_links(session, doc),
        "tree": await engine.subtree(session, doc, user_id, is_manager),
        "open_children": await engine.open_children(session, doc.post.id),
        "cancel_below": await engine.open_below(session, doc.post.id),
        "can_add_child": engine.may_add_child(doc, user_id, access.write)
        and doc.task.status != "canceled",
        "later_than_parent": engine.later_than_parent(doc),
        **await approval_context(session, authz, doc),
        "is_owner": doc.is_owner(user_id),
        "is_assignee": doc.is_assignee(user_id),
        "can_change_owner": engine.may_change_owner(doc, user_id, is_manager)
        and doc.task.status not in ("done", "canceled"),
        **await move_context(session, doc, user_id, is_manager),
        "is_upper_owner": doc.is_upper_owner(user_id),
        "can_change_assignees": doc.is_owner(user_id)
        and doc.task.status not in ("done", "canceled"),
        "can_edit": (doc.is_owner(user_id) or doc.post.author_id == user_id)
        and doc.task.status != "canceled",
        "max_assignees": engine.MAX_ASSIGNEES,
        "people_url": f"/channels/{doc.channel.id}/task-people",
        "show_thread": can_view_replies(access, doc.post, user_id),
        # 기록 탭은 쓰레드를 볼 수 있는 사람에게만 보인다. 예전에 쓰레드 안에 있던 기록이다.
        "changes": await engine.change_lines(session, doc.post.id)
        if can_view_replies(access, doc.post, user_id)
        else None,
    }


async def move_context(session: AsyncSession, doc: TaskDoc, user_id: int, is_manager: bool) -> dict:
    """옮기기 단추. 올리기는 하위 할 일만, 내리기는 같은 단계에 내릴 곳이 있을 때만 보인다."""
    if not engine.may_change_owner(doc, user_id, is_manager) or doc.task.status == "canceled":
        return {"can_move_up": False, "move_targets": []}
    return {
        "can_move_up": doc.parent is not None,
        "move_targets": await engine.move_down_targets(session, doc),
    }


@router.get("/tasks/{post_id}", response_class=HTMLResponse, response_model=None)
async def task_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> Response:
    if await session.get(ScheduleEvent, post_id) is not None:
        # 일정은 일정 메뉴로 옮겼다. 예전 알림·링크는 일정 화면으로 보낸다.
        return event_address(post_id, request.url.query)
    doc, access = await open_doc(session, authz, post_id)
    return templates.TemplateResponse(
        request,
        "task.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            **await task_context(session, authz, doc, access),
            "back": back_link(request, doc.channel),
            "live_channel": (await authz.access(doc.channel)).can_enter,
        },
    )


@router.get("/tasks/{post_id}/detail", response_class=HTMLResponse)
async def task_detail(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """채널 목록에서 고른 할 일을 그 행 아래에 펼친다. 쓰레드는 오른쪽 창에 연다."""
    doc, access = await open_doc(session, authz, post_id)
    context = await task_context(session, authz, doc, access)
    return fragment("partials/task_inline.html", detail="partials/task_detail.html", **context)


@router.post("/tasks/{post_id}/status")
async def change_status(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    action: Annotated[str, Form(max_length=20)],
    expected: Annotated[str, Form(alias="from", max_length=20)],
    note: Note = "",
) -> Response:
    doc, _ = await open_doc(session, authz, post_id, lock=True)
    try:
        touched = await engine.change_status(
            session,
            doc,
            authz.user,
            action,
            expected,
            note,
            is_manager=await authz.is_manager(doc.channel),
        )
    except TaskError as error:
        raise failed(error) from error
    return await respond(request, session, doc, authz.user.id, set(), touched)


@router.post("/tasks/{post_id}/assignees")
async def change_assignees(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep, people: Picks = None
) -> Response:
    doc, _ = await open_doc(session, authz, post_id, lock=True)
    try:
        picked = await engine.expand_people(session, doc.channel, people or [])
        changed = await engine.change_assignees(session, doc, authz.user, picked)
    except TaskError as error:
        raise failed(error) from error
    return await respond(request, session, doc, authz.user.id, changed)


@router.post("/tasks/{post_id}/owner")
async def change_owner(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep, owner: People = None
) -> Response:
    doc, _ = await open_doc(session, authz, post_id, lock=True)
    if len(owner or []) != 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "책임자를 한 명 지정해 주세요.")
    try:
        changed = await engine.change_owner(
            session, doc, authz.user, owner[0], is_manager=await authz.is_manager(doc.channel)
        )
    except TaskError as error:
        raise failed(error) from error
    return await respond(request, session, doc, authz.user.id, changed)


# 옮기기


@router.post("/tasks/{post_id}/level")
async def move_level(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    direction: Annotated[str, Form(max_length=10)],
    target: Annotated[int | None, Form()] = None,
) -> Response:
    """한 단계 위로 올리거나 같은 단계의 할 일 아래로 내린다.

    목록의 트리가 바뀌므로 화면을 다시 연다."""
    doc, _ = await open_doc(session, authz, post_id, lock=True)
    try:
        touched = await engine.move_task(
            session,
            doc,
            authz.user,
            direction,
            target,
            is_manager=await authz.is_manager(doc.channel),
        )
    except TaskError as error:
        raise failed(error) from error
    await respond(request, session, doc, authz.user.id, set(), touched)
    return Response(headers={"HX-Refresh": "true"})


# 고치기


@router.get("/tasks/{post_id}/edit", response_class=HTMLResponse)
async def edit_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    doc, _ = await open_doc(session, authz, post_id)
    if not (doc.is_owner(authz.user.id) or doc.post.author_id == authz.user.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "작성자와 책임자만 고칠 수 있습니다.")
    return templates.TemplateResponse(
        request,
        form_template(request),
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            **FORM,
            "heading": "할 일 고치기",
            "channel": doc.channel,
            "doc": doc,
            "can_change_due": doc.is_owner(authz.user.id),
            "files": await current_files(session, doc.post.id),
        },
    )


@router.post("/tasks/{post_id}/edit", dependencies=[Depends(check_upload_size)])
async def edit_task(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Title,
    body: Body = "",
    due_date: DueDate = "",
    due_time: DueTime = "",
    start_date: DueDate = "",
    files: Files = None,
) -> Response:
    doc, _ = await open_doc(session, authz, post_id, lock=True)
    if not doc.is_owner(authz.user.id):
        # 시작일·기한 칸은 책임자에게만 보인다. 작성자가 보낸 값은 지금 값으로 본다.
        due_date = doc.task.due_date.isoformat() if doc.task.due_date else ""
        due_time = doc.task.due_time.strftime("%H:%M") if doc.task.due_time else ""
        start_date = doc.task.start_date.isoformat() if doc.task.start_date else ""
    try:
        body_changed = await engine.edit_task(
            session,
            doc,
            authz.user,
            title=title,
            body=body,
            due_date=due_date,
            due_time=due_time,
            start_date=start_date,
        )
    except TaskError as error:
        raise failed(error) from error
    if body_changed:
        await apply_mentions(session, doc.post, None, doc.channel)
    # 고치면서 파일을 더 붙인다. 붙은 파일을 빼는 것은 내용 탭의 삭제 단추로 한다.
    uploads = [file for file in files or [] if file.filename]
    limit = get_settings().max_files_per_post
    if uploads and len(await current_files(session, doc.post.id)) + len(uploads) > limit:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"첨부는 {limit}개까지 가능합니다.")
    await store_attachments(session, doc.post, uploads)
    return await respond(request, session, doc, authz.user.id, set())


# 결재 올리기(7절)


async def approval_context(session: AsyncSession, authz: Authorizer, doc: TaskDoc) -> dict:
    """할 일 화면의 결재 칸. 올릴 수 있는 결재 채널은 설정된 채널 중 쓰기 권한이 있는 곳이다."""
    targets = await linking.approval_targets(session, doc.channel.id)
    linked = await linking.linked_approvals(session, doc.post.id)
    live = any(row.live for row in linked)
    raise_targets = []
    if targets and not live and linking.may_raise(doc, authz.user.id):
        raise_targets = [target for target, _ in targets if (await authz.access(target)).write]
    return {
        "approval_linked": bool(targets) or bool(linked),
        "approvals": linked,
        "raise_targets": raise_targets,
        "can_raise": linking.may_raise(doc, authz.user.id) and bool(targets) and not live,
        "changed_since_raise": live and await linking.changed_since_raise(session, doc),
    }


@router.post("/channels/{channel_id}/task/approval-targets")
async def save_approval_target(
    channel_id: int,
    session: SessionDep,
    user: CurrentUser,
    target_channel_id: Annotated[int, Form()],
    is_default: Annotated[bool, Form()] = False,
    remove: Annotated[bool, Form()] = False,
) -> Response:
    """그룹 관리자가 할 일을 올릴 결재 채널을 정한다. 지정하지 않은 채널로는 올릴 수 없다."""
    channel = await managed_channel(session, channel_id, user)
    if channel.type != "task":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "할 일 채널이 아닙니다.")
    target = await session.get(Channel, target_channel_id)
    if target is None or target.type != "approval" or target.group.archived_at is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "결재 채널만 지정할 수 있습니다.")
    await session.execute(select(Channel.id).where(Channel.id == channel.id).with_for_update())
    rows = {
        row.target_channel_id: row
        for row in await session.scalars(
            select(TaskApprovalTarget).where(TaskApprovalTarget.channel_id == channel.id)
        )
    }
    before = sorted(rows)
    if remove:
        if target.id in rows:
            await session.delete(rows.pop(target.id))
    else:
        if target.id not in rows:
            rows[target.id] = TaskApprovalTarget(
                channel_id=channel.id, target_channel_id=target.id, is_default=not rows
            )
            session.add(rows[target.id])
        if is_default:
            for row in rows.values():
                row.is_default = row.target_channel_id == target.id
    record_audit(
        session,
        actor_id=user.id,
        action="task.approval_target",
        target_type="channel",
        target_id=channel.id,
        target_channel_id=target.id,
        is_default=is_default,
        before=before,
        after=sorted(rows),
    )
    await session.commit()
    return Response(headers=REFRESH)


# 보드와 달력(9절)


@router.get("/channels/{channel_id}/board", response_class=HTMLResponse)
async def board_view(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    mine: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    channel, access = await task_channel(session, authz, channel_id)
    data = await views.board(session, channel, access, authz.user.id, mine)
    return fragment("partials/task_board.html", channel=channel, board=data)


@router.post("/tasks/{post_id}/move", response_class=HTMLResponse)
async def move_card(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    to: Annotated[str, Form(max_length=20)],
    expected: Annotated[str, Form(alias="from", max_length=20)],
    note: Note = "",
    mine: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    """보드에서 끌어 놓은 칸을 상태 동작으로 바꿔 처리하고 보드를 다시 그린다."""
    doc, access = await open_doc(session, authz, post_id, lock=True)
    action = views.move_action(expected, to)
    if action is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"{STATUS_LABELS.get(expected, expected)}에서 "
            f"{STATUS_LABELS.get(to, to)}(으)로는 옮길 수 없습니다.",
        )
    try:
        touched = await engine.change_status(
            session,
            doc,
            authz.user,
            action,
            expected,
            note,
            is_manager=await authz.is_manager(doc.channel),
        )
    except TaskError as error:
        raise failed(error) from error
    others = {*touched, *([doc.parent.post_id] if doc.parent else [])}
    for one in [doc.post.id, *sorted(others - {doc.post.id})]:
        await publish(session, Event("updated", doc.channel.id, one, authz.user.id))
    await publish_counts(session, doc.people | {authz.user.id})
    await session.commit()
    data = await views.board(
        session, doc.channel, await authz.access(doc.channel), authz.user.id, mine
    )
    return fragment("partials/task_board.html", channel=doc.channel, board=data)


@router.get("/channels/{channel_id}/calendar", response_class=HTMLResponse)
async def calendar_view(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    month: Annotated[str, Query(max_length=7)] = "",
    week: Annotated[str, Query(max_length=10)] = "",
    mode: Annotated[str, Query(max_length=10)] = "month",
) -> HTMLResponse:
    channel, access = await task_channel(session, authz, channel_id)
    picked = views.parse_day(week)
    data = await views.calendar(
        session,
        views.channel_sources(channel, access, authz.user.id),
        picked.replace(day=1) if picked and not month else views.parse_month(month),
        picked,
        mode,
    )
    return fragment("partials/task_calendar.html", channel=channel, calendar=data)


@router.get("/channels/{channel_id}/calendar/day", response_class=HTMLResponse)
async def calendar_day(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    day: Annotated[str, Query(alias="date", max_length=10)],
) -> HTMLResponse:
    channel, access = await task_channel(session, authz, channel_id)
    picked = views.parse_day(day)
    if picked is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "날짜 형식이 맞지 않습니다.")
    data = await views.one_day(
        session, views.channel_sources(channel, access, authz.user.id), picked
    )
    return fragment("partials/task_day.html", channel=channel, day=data)


@router.post("/channels/{channel_id}/task/default-view")
async def save_default_view(
    channel_id: int,
    session: SessionDep,
    user: CurrentUser,
    view: Annotated[str, Form(max_length=10)],
) -> Response:
    channel = await managed_channel(session, channel_id, user)
    if channel.type != "task":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "할 일 채널이 아닙니다.")
    if view not in views.VIEWS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "목록, 보드, 달력 중에서 골라 주세요.")
    before = channel.default_view or "list"
    channel.default_view = view
    record_audit(
        session,
        actor_id=user.id,
        action="channel.update",
        target_type="channel",
        target_id=channel.id,
        before={"default_view": before},
        after={"default_view": view},
    )
    await session.commit()
    return Response(headers=REFRESH)


# 책임자가 없는 할 일(11절). 그룹 관리자는 글 권한 없이 제목과 사람만 보고 책임자를 정한다.


@router.get("/channels/{channel_id}/task/manager-people")
async def manager_people(
    channel_id: int, session: SessionDep, user: CurrentUser, q: Search = ""
) -> list[dict[str, object]]:
    channel = await managed_channel(session, channel_id, user)
    if channel.type != "task":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "할 일 채널이 아닙니다.")
    return await search_people(session, q, within=await engine.channel_readers(session, channel))


@router.post("/tasks/{post_id}/manager-owner")
async def manager_owner(
    post_id: int, session: SessionDep, user: CurrentUser, owner: People = None
) -> Response:
    post = await session.get(Post, post_id, with_for_update=True)
    if post is None or post.deleted_at is not None:
        raise not_found()
    channel = await managed_channel(session, post.channel_id, user)
    doc = (
        await engine.load_doc(session, post, channel, lock=True) if channel.type == "task" else None
    )
    if doc is None:
        raise not_found()
    if len(owner or []) != 1:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "책임자를 한 명 지정해 주세요.")
    try:
        changed = await engine.change_owner(session, doc, user, owner[0], is_manager=True)
    except TaskError as error:
        raise failed(error) from error
    await publish(session, Event("updated", channel.id, post.id, user.id))
    await publish_counts(session, changed | {user.id})
    await session.commit()
    return Response(headers=REFRESH)
