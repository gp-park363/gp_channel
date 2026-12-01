"""시스템 건의 화면(suggest_channel.md).

목록, 올리기, 건의 화면과 쓰레드, 처리, 건의 관리자 지정.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import func, select

from app.core.db import SessionDep
from app.core.deps import AdminUser, AuthzDep, current_user, require_admin
from app.core.markdown import render_markdown
from app.core.templating import fragment, templates
from app.models import (
    SUGGEST_RESULTS,
    SUGGEST_STATUSES,
    Channel,
    Post,
    PostRevision,
    Suggestion,
    User,
)
from app.routers.posts import Files, check_upload_size, require_content, store_attachments
from app.services import suggest as suggestions
from app.services.approvals import search_people
from app.services.audit import record_audit
from app.services.navigation import build_navigation
from app.services.permissions import suggest_managers, suggest_viewers
from app.services.realtime import publish_counts

router = APIRouter(tags=["suggest"], include_in_schema=False, dependencies=[Depends(current_user)])

MAX_BODY_LENGTH = 50_000


async def notify_viewers(session, post_id: int, extra=()) -> None:
    """건의를 볼 수 있는 사람의 개수 연결을 깨운다. 메뉴 배지와 열린 화면이 새로 그려진다."""
    await publish_counts(session, await suggest_viewers(session, post_id) | set(extra))


def not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "건의를 찾을 수 없습니다.")


def redirect(url: str) -> Response:
    return Response(headers={"HX-Redirect": url})


async def page(request: Request, authz, template: str, **context) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        template,
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "suggest",
            "root_tab": True,
            "is_manager": await authz.is_suggest_manager(),
            "statuses": SUGGEST_STATUSES,
            "results": SUGGEST_RESULTS,
            **context,
        },
    )


@router.get("/suggest", response_class=HTMLResponse)
async def index(
    request: Request,
    session: SessionDep,
    authz: AuthzDep,
    state: Annotated[str, Query(alias="status", max_length=20)] = "",
    q: Annotated[str, Query(max_length=100)] = "",
    page_no: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    """관리자는 기본으로 처리 중인 건의를, 그 밖의 사람은 내 건의 전부를 본다."""
    manager = await authz.is_suggest_manager()
    if state not in suggestions.FILTERS:
        state = "open" if manager else "all"
    rows, has_more = await suggestions.list_suggestions(
        session, authz.user.id, manager=manager, status=state, q=q, page=page_no
    )
    return await page(
        request,
        authz,
        "suggest_list.html",
        rows=rows,
        has_more=has_more,
        page_no=page_no,
        state=state,
        filters=suggestions.FILTERS,
        q=q,
    )


@router.get("/suggest/new", response_class=HTMLResponse)
async def new(request: Request, authz: AuthzDep) -> HTMLResponse:
    return await page(request, authz, "suggest_new.html")


@router.post("/suggest", dependencies=[Depends(check_upload_size)])
async def create(
    session: SessionDep,
    authz: AuthzDep,
    title: Annotated[str, Form(max_length=200)] = "",
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
    files: Files = None,
) -> Response:
    files = files or []
    require_content(body, files)
    try:
        channel = await suggestions.suggest_channel(session, authz.user.id)
        post = await suggestions.write_suggestion(
            session, channel, authz.user, title=title, body=body
        )
    except suggestions.SuggestError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    await store_attachments(session, post, files)
    await notify_viewers(session, post.id)
    await session.commit()
    return redirect(f"/suggest/{post.id}")


async def visible_suggestion(session, authz, post_id: int) -> tuple[Post, Suggestion]:
    """볼 수 없는 건의는 있는지도 알리지 않는다."""
    post = await session.get(Post, post_id)
    row = await session.get(Suggestion, post_id)
    if (
        post is None
        or row is None
        or post.parent_post_id is not None
        or post.deleted_at is not None
        or not await authz.can_view_suggestion(post.id)
    ):
        raise not_found()
    return post, row


@router.get("/suggest/{post_id}", response_class=HTMLResponse)
async def read(request: Request, post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """건의 본문 화면. 대화는 오른쪽 쓰레드 창(/suggest/{id}/thread)에서 연다."""
    post, row = await visible_suggestion(session, authz, post_id)
    author = await session.get(User, post.author_id)
    return await page(
        request,
        authz,
        "suggest.html",
        post=post,
        suggestion=row,
        author_name=author.name if author else "",
        attachments=await suggestions.attachments(session, post.id),
        body_html=render_markdown(post.body_md),
        members=await suggestions.members(session, post.id),
        reply_count=await suggestions.reply_count(session, post.id),
        can_edit=post.author_id == authz.user.id and suggestions.can_edit(row),
        can_delete=post.author_id == authz.user.id and suggestions.can_delete(row),
        next_status=suggestions.NEXT.get(row.status),
        registered_results=suggestions.REGISTERED_RESULTS,
        previous_status=row.done_from
        if row.status == "done"
        else suggestions.PREVIOUS.get(row.status),
    )


@router.get("/suggest/{post_id}/thread", response_class=HTMLResponse)
async def thread(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """쓰레드 창에 넣을 대화. 열면 마지막 답글까지 읽은 것으로 한다."""
    post, row = await visible_suggestion(session, authz, post_id)
    if await suggestions.mark_read(session, post, authz.user.id):
        await publish_counts(session, [authz.user.id])
        await session.commit()
    channel = await session.get(Channel, post.channel_id)
    access = await authz.post_access(channel, post, None)
    author = await session.get(User, post.author_id)
    return fragment(
        "partials/suggest_thread.html",
        post=post,
        suggestion=row,
        statuses=SUGGEST_STATUSES,
        author_name=author.name if author else "",
        replies=await suggestions.replies(session, post, await suggest_managers(session)),
        can_reply=access.reply_write,
        me=authz.user.id,
    )


@router.post(
    "/suggest/{post_id}/replies",
    response_class=HTMLResponse,
    dependencies=[Depends(check_upload_size)],
)
async def reply(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
    files: Files = None,
) -> HTMLResponse:
    """쓴 답글 한 개를 돌려준다. 쓰레드 창이 목록 끝에 붙인다."""
    files = files or []
    post, _ = await visible_suggestion(session, authz, post_id)
    # 완료와 답글이 겹쳐도 완료 뒤에 답글이 남지 않도록 상태 행을 잡고 다시 본다.
    row = await session.get(Suggestion, post.id, with_for_update=True, populate_existing=True)
    if row.status == "done":
        raise HTTPException(status.HTTP_409_CONFLICT, "완료된 건의에는 답글을 쓸 수 없습니다.")
    require_content(body, files)
    created = await suggestions.write_reply(session, post, authz.user, body)
    await store_attachments(session, created, files)
    await notify_viewers(session, post.id)
    await session.commit()
    managers = await suggest_managers(session)
    views = await suggestions.replies(session, post, managers)
    view = next(item for item in views if item.post.id == created.id)
    return fragment("partials/suggest_reply.html", r=view, can_reply=True, me=authz.user.id)


# 처리와 참여자(관리자) -------------------------------------------------------------------------


async def managed_suggestion(session, authz, post_id: int) -> Post:
    post, _ = await visible_suggestion(session, authz, post_id)
    if not await authz.is_suggest_manager():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "건의 관리자만 할 수 있습니다.")
    return post


@router.post("/suggest/{post_id}/status")
async def change_status(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    action: Annotated[str, Form(pattern="^(advance|complete|revert)$")],
    expected: Annotated[str, Form(max_length=10)],
    result: Annotated[str, Form(max_length=10)] = "",
    note: Annotated[str, Form(max_length=2000)] = "",
) -> Response:
    """다음 단계, 완료(결과 선택), 한 단계 되돌리기(suggest_channel.md 2절)."""
    post = await managed_suggestion(session, authz, post_id)
    try:
        change = await suggestions.change_status(
            session, post, authz.user, action=action, expected=expected, result=result, note=note
        )
    except suggestions.SuggestError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    record_audit(
        session,
        actor_id=authz.user.id,
        action="suggest.status",
        target_type="post",
        target_id=post.id,
        before=change.before,
        after=change.after,
        result=change.result,
    )
    await notify_viewers(session, post.id)
    await session.commit()
    return redirect(f"/suggest/{post.id}")


@router.get("/suggest/{post_id}/people")
async def member_candidates(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    q: Annotated[str, Query(max_length=100)] = "",
) -> list[dict[str, object]]:
    post = await managed_suggestion(session, authz, post_id)
    return await suggestions.member_candidates(session, post.id, q)


@router.post("/suggest/{post_id}/members")
async def add_members(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    people: Annotated[list[int] | None, Form()] = None,
) -> Response:
    post = await managed_suggestion(session, authz, post_id)
    try:
        added = await suggestions.add_members(session, post, people or [], authz.user.id)
    except suggestions.SuggestError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    for user_id in sorted(added):
        record_audit(
            session,
            actor_id=authz.user.id,
            action="suggest.member_add",
            target_type="post",
            target_id=post.id,
            user_id=user_id,
        )
    await notify_viewers(session, post.id)
    await session.commit()
    return redirect(f"/suggest/{post.id}")


@router.post("/suggest/{post_id}/members/{user_id}/delete")
async def remove_member(
    post_id: int, user_id: int, session: SessionDep, authz: AuthzDep
) -> Response:
    post = await managed_suggestion(session, authz, post_id)
    try:
        removed = await suggestions.remove_member(session, post, user_id)
    except suggestions.SuggestError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    if removed:
        record_audit(
            session,
            actor_id=authz.user.id,
            action="suggest.member_remove",
            target_type="post",
            target_id=post.id,
            user_id=user_id,
        )
    await notify_viewers(session, post.id, [user_id])
    await session.commit()
    return redirect(f"/suggest/{post.id}")


# 고치기와 지우기(등록자, 답글 쓴 사람) ---------------------------------------------------------


async def own_suggestion(session, authz, post_id: int) -> tuple[Post, Suggestion]:
    post, _ = await visible_suggestion(session, authz, post_id)
    if post.author_id != authz.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "올린 사람만 할 수 있습니다.")
    row = await session.get(Suggestion, post.id, with_for_update=True, populate_existing=True)
    return post, row


async def save_revision(session, post: Post, editor_id: int) -> None:
    """고치기 전 내용을 남긴다(일반 글과 같은 post_revision)."""
    version = await session.scalar(
        select(func.coalesce(func.max(PostRevision.version), 0)).where(
            PostRevision.post_id == post.id
        )
    )
    session.add(
        PostRevision(
            post_id=post.id,
            version=(version or 0) + 1,
            title=post.title,
            body_md=post.body_md,
            edited_by=editor_id,
        )
    )


@router.get("/suggest/{post_id}/edit", response_class=HTMLResponse)
async def edit_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    post, row = await own_suggestion(session, authz, post_id)
    if not suggestions.can_edit(row):
        raise HTTPException(status.HTTP_409_CONFLICT, "확정된 건의는 고칠 수 없습니다.")
    return await page(request, authz, "suggest_new.html", post=post)


@router.post("/suggest/{post_id}/edit")
async def edit(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Annotated[str, Form(max_length=200)] = "",
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
) -> Response:
    """확정 전까지 등록자가 제목과 본문을 고친다. 첨부는 그대로 둔다."""
    post, row = await own_suggestion(session, authz, post_id)
    if not suggestions.can_edit(row):
        raise HTTPException(status.HTTP_409_CONFLICT, "확정된 건의는 고칠 수 없습니다.")
    if not title.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "제목을 입력해 주세요.")
    if not body.strip() and not await suggestions.attachments(session, post.id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "내용을 입력해 주세요.")
    if title.strip() != post.title or body != post.body_md:
        await save_revision(session, post, authz.user.id)
        post.title = title.strip()
        post.body_md = body
        post.edited_at = datetime.now(UTC)
    await notify_viewers(session, post.id)
    await session.commit()
    return redirect(f"/suggest/{post.id}")


@router.post("/suggest/{post_id}/delete")
async def delete(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """접수 전까지 등록자가 지운다. 행은 지운 표시만 한다."""
    post, row = await own_suggestion(session, authz, post_id)
    if not suggestions.can_delete(row):
        raise HTTPException(status.HTTP_409_CONFLICT, "접수된 건의는 지울 수 없습니다.")
    post.deleted_at = datetime.now(UTC)
    post.deleted_by = authz.user.id
    record_audit(
        session,
        actor_id=authz.user.id,
        action="post.delete",
        target_type="post",
        target_id=post.id,
        channel_id=post.channel_id,
    )
    await notify_viewers(session, post.id)
    await session.commit()
    return redirect("/suggest")


async def own_reply(session, authz, reply_id: int) -> tuple[Post, Post]:
    """완료 전까지 자기 답글만 고치고 지운다."""
    reply = await session.get(Post, reply_id, with_for_update=True)
    if reply is None or reply.parent_post_id is None or reply.deleted_at is not None:
        raise not_found()
    post, _ = await visible_suggestion(session, authz, reply.parent_post_id)
    if reply.author_id != authz.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "본인 답글만 고칠 수 있습니다.")
    row = await session.get(Suggestion, post.id, with_for_update=True, populate_existing=True)
    if row.status == "done":
        raise HTTPException(status.HTTP_409_CONFLICT, "완료된 건의의 답글은 고칠 수 없습니다.")
    return post, reply


@router.post("/suggest/replies/{reply_id}/edit", response_class=HTMLResponse)
async def edit_reply(
    reply_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
) -> HTMLResponse:
    post, reply = await own_reply(session, authz, reply_id)
    if not body.strip() and not await suggestions.attachments(session, reply.id):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "내용을 입력해 주세요.")
    if body != reply.body_md:
        await save_revision(session, reply, authz.user.id)
        reply.body_md = body
        reply.edited_at = datetime.now(UTC)
    await notify_viewers(session, post.id)
    await session.commit()
    views = await suggestions.replies(session, post, await suggest_managers(session))
    view = next(item for item in views if item.post.id == reply.id)
    return fragment("partials/suggest_reply.html", r=view, can_reply=True, me=authz.user.id)


@router.post("/suggest/replies/{reply_id}/delete", response_class=HTMLResponse)
async def delete_reply(reply_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    _, reply = await own_reply(session, authz, reply_id)
    reply.deleted_at = datetime.now(UTC)
    reply.deleted_by = authz.user.id
    record_audit(
        session,
        actor_id=authz.user.id,
        action="post.delete",
        target_type="post",
        target_id=reply.id,
        channel_id=reply.channel_id,
    )
    await notify_viewers(session, reply.parent_post_id)
    await session.commit()
    return HTMLResponse("")


# 건의 관리자 지정(시스템 관리자) --------------------------------------------------------------


@router.get(
    "/admin/suggest-managers",
    response_class=HTMLResponse,
    dependencies=[Depends(require_admin)],
)
async def managers_page(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    return await page(
        request,
        authz,
        "admin_suggest_managers.html",
        active_tab="more",
        managers=await suggestions.designated_managers(session),
    )


@router.get("/admin/suggest-managers/people", dependencies=[Depends(require_admin)])
async def manager_candidates(
    session: SessionDep, user: AdminUser, q: Annotated[str, Query(max_length=100)] = ""
) -> list[dict[str, object]]:
    return await search_people(session, q, [user.id])


@router.post("/admin/suggest-managers")
async def add_managers(
    session: SessionDep,
    user: AdminUser,
    people: Annotated[list[int] | None, Form()] = None,
) -> Response:
    try:
        added = await suggestions.add_managers(session, people or [], user.id)
    except suggestions.SuggestError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    for user_id in sorted(added):
        record_audit(
            session,
            actor_id=user.id,
            action="suggest.manager_add",
            target_type="user",
            target_id=user_id,
        )
    await publish_counts(session, added)
    await session.commit()
    return redirect("/admin/suggest-managers")


@router.post("/admin/suggest-managers/{user_id}/delete")
async def remove_manager(user_id: int, session: SessionDep, user: AdminUser) -> Response:
    if await suggestions.remove_manager(session, user_id):
        record_audit(
            session,
            actor_id=user.id,
            action="suggest.manager_remove",
            target_type="user",
            target_id=user_id,
        )
    await publish_counts(session, [user_id])
    await session.commit()
    return redirect("/admin/suggest-managers")
