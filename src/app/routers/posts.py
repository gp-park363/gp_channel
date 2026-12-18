from datetime import UTC, datetime
from typing import Annotated
from uuid import uuid4

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.deps import AuthzDep, current_user
from app.core.markdown import render_markdown
from app.core.templating import fragment, templates
from app.models import (
    SYSTEM_CHANNEL_TYPES,
    Approval,
    Attachment,
    Channel,
    Department,
    MentionAck,
    Post,
    PostRevision,
    Reaction,
    User,
)
from app.services import notify
from app.services.audit import record_audit
from app.services.flows import add_note, load_doc, participants
from app.services.mentions import MentionError, sync_mentions
from app.services.navigation import build_navigation
from app.services.permissions import (
    Authorizer,
    ChannelAccess,
    access_for_users,
    can_view_replies,
    can_write_reply,
    document_users,
)
from app.services.post_views import (
    EMOJIS,
    REMOVED_HTML,
    build_views,
    can_view_any,
    pinned_views,
    timeline_posts,
    timeline_template,
)
from app.services.realtime import Event, publish, publish_counts
from app.services.storage import mime_for, put_file
from app.services.tasks import children as task_children
from app.services.thread_reads import TRACKED_TYPES, mark_read

router = APIRouter(tags=["posts"], include_in_schema=False, dependencies=[Depends(current_user)])

MAX_BODY_LENGTH = 50_000
MENTION_CANDIDATES = 8
Files = Annotated[list[UploadFile] | None, File()]
Body = Annotated[str, Form(max_length=MAX_BODY_LENGTH)]


def is_document(post: Post, channel: Channel) -> bool:
    return channel.type == "doc" and post.parent_post_id is None


def not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "글을 찾을 수 없습니다.")


def reject_mail(channel: Channel) -> None:
    """메일, 건의, 결재는 전용 화면에서만 답하고 고친다. 일정은 쓰레드만 함께 쓴다.

    일반 글 경로의 쓰레드, 수정, 삭제, 반응은 막는다.
    """
    label = SYSTEM_CHANNEL_TYPES.get(channel.type)
    # 개인 일정의 쓰레드는 일반 글 경로를 그대로 쓴다. 볼 사람은 post_access가 정한다.
    if label is not None and channel.type != "schedule":
        raise HTTPException(status.HTTP_409_CONFLICT, f"{label} 화면에서 다룹니다.")


async def channel_access(
    session: AsyncSession, authz: Authorizer, channel_id: int
) -> tuple[Channel, ChannelAccess]:
    channel = await session.get(Channel, channel_id)
    access = await authz.access(channel) if channel else None
    if channel is None or access is None or not access.can_enter:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "채널을 찾을 수 없습니다.")
    return channel, access


async def post_context(
    session: AsyncSession, authz: Authorizer, post_id: int, *, lock: bool = False
) -> tuple[Post, Post | None, Channel, ChannelAccess]:
    """볼 수 없는 글은 존재 여부도 알리지 않도록 모두 404로 돌려준다."""
    post = await session.get(Post, post_id, with_for_update=lock or None)
    if post is None:
        raise not_found()
    channel = await session.get(Channel, post.channel_id)
    parent = await session.get(Post, post.parent_post_id) if post.parent_post_id else None
    access = await authz.post_access(channel, post, parent) if channel else None
    if channel is None or access is None or not can_view_any(access, post, parent, authz.user.id):
        raise not_found()
    return post, parent, channel, access


def check_upload_size(request: Request) -> None:
    settings = get_settings()
    limit = (settings.max_upload_mb * settings.max_files_per_post + 1) * 1024 * 1024
    if int(request.headers.get("content-length") or 0) > limit:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "첨부 용량이 너무 큽니다.")


async def store_attachments(
    session: AsyncSession, post: Post, files: list[UploadFile]
) -> list[Attachment]:
    settings = get_settings()
    uploads = [file for file in files if file.filename]
    if len(uploads) > settings.max_files_per_post:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"첨부는 {settings.max_files_per_post}개까지 가능합니다.",
        )
    checked = []
    for file in uploads:
        name = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1][:255]
        mime = mime_for(name)
        if mime is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, f"허용하지 않는 파일 형식입니다: {name}"
            )
        if (file.size or 0) > settings.max_upload_mb * 1024 * 1024:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"파일은 {settings.max_upload_mb}MB까지 가능합니다: {name}",
            )
        checked.append((file, name, mime))
    stored = []
    for file, name, mime in checked:
        key = f"attachments/{uuid4().hex}"
        await put_file(key, file.file, mime)
        row = Attachment(
            post_id=post.id, file_name=name, storage_key=key, size=file.size or 0, mime=mime
        )
        session.add(row)
        stored.append(row)
    return stored


async def apply_mentions(
    session: AsyncSession, post: Post, parent: Post | None, channel: Channel
) -> None:
    if post.is_draft:
        # 임시저장은 대상자가 볼 수 없다. 상신할 때 멘션을 처리한다.
        return
    try:
        change = await sync_mentions(session, post, parent, channel)
    except MentionError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    await publish_counts(session, change.changed)
    await notify.enqueue(session, "mention", post.id, change.added, post.author_id)


def require_content(body: str, files: list[UploadFile]) -> None:
    if not body.strip() and not any(file.filename for file in files):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "내용을 입력해 주세요.")


async def card(
    session: AsyncSession,
    authz: Authorizer,
    post: Post,
    parent: Post | None,
    channel: Channel,
    access: ChannelAccess,
) -> HTMLResponse:
    """글에서 무언가 누른 뒤 그 자리를 바꿀 조각.

    소통 채널 원글의 카드는 쓰레드 창 맨 위에만 있고, 목록에는 요약 행이 있다.
    """
    (view,) = await build_views(session, [post], authz, channel, access, parent)
    if view.compact:
        if view.can_open_thread and not view.is_deleted:
            return fragment("partials/post_card.html", v=view, in_thread=True)
        return fragment("partials/post_row.html", v=view)
    return fragment("partials/post_card.html", v=view)


@router.post("/preview", response_class=HTMLResponse)
async def preview(body: Body = "") -> HTMLResponse:
    return fragment("partials/preview.html", html=render_markdown(body))


@router.get("/channels/{channel_id}/posts", response_class=HTMLResponse)
async def older_posts(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    before: Annotated[int | None, Query()] = None,
) -> HTMLResponse:
    channel, access = await channel_access(session, authz, channel_id)
    posts, has_more = await timeline_posts(session, channel, access, authz.user.id, before)
    views = await build_views(session, posts, authz, channel, access)
    return fragment("partials/post_page.html", views=views, has_more=has_more, channel=channel)


@router.post(
    "/channels/{channel_id}/posts",
    response_class=HTMLResponse,
    dependencies=[Depends(check_upload_size)],
)
async def create_post(
    channel_id: int, session: SessionDep, authz: AuthzDep, body: Body = "", files: Files = None
) -> HTMLResponse:
    files = files or []
    channel, access = await channel_access(session, authz, channel_id)
    if not access.write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "쓰기 권한이 없습니다.")
    if channel.type != "talk":
        raise HTTPException(
            status.HTTP_409_CONFLICT, "이 채널 유형의 글쓰기는 아직 열리지 않았습니다."
        )
    require_content(body, files)
    post = Post(channel_id=channel.id, author_id=authz.user.id, body_md=body)
    session.add(post)
    await session.flush()
    await apply_mentions(session, post, None, channel)
    await store_attachments(session, post, files)
    await publish(session, Event("created", channel.id, post.id, authz.user.id))
    await session.commit()
    (view,) = await build_views(session, [post], authz, channel, access)
    return fragment(timeline_template(view), v=view)


@router.get("/posts/{post_id}/thread", response_class=HTMLResponse)
async def thread(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    post, parent, channel, access = await post_context(session, authz, post_id)
    # 메일 회신에는 특정인 회신이 섞여 있어 메일 화면이 사람마다 걸러 보여 준다.
    reject_mail(channel)
    if (
        parent is not None
        or post.deleted_at is not None
        or not can_view_replies(access, post, authz.user.id)
    ):
        raise not_found()
    replies = await session.scalars(
        select(Post)
        .where(Post.parent_post_id == post.id, Post.deleted_at.is_(None))
        .order_by(Post.id)
    )
    replies = list(replies)
    if channel.type in TRACKED_TYPES:
        # 할 일·소통 목록의 새 답글 수는 쓰레드를 연 때까지 본 것으로 친다.
        # 채널 목록의 새 답글 점도 지워지도록 개수 연결을 깨운다.
        await mark_read(session, authz.user.id, post.id)
        await publish_counts(session, [authz.user.id])
        await session.commit()
    (root,) = await build_views(session, [post], authz, channel, access)
    views = await build_views(session, replies, authz, channel, access, post)
    # 할 일·일정의 변경 기록은 쓰레드가 아니라 상세의 기록 탭에 둔다(partials/change_log.html).
    return fragment(
        "partials/thread.html",
        root=root,
        replies=views,
        can_reply=can_write_reply(access, post, authz.user.id),
    )


@router.post(
    "/posts/{post_id}/replies",
    response_class=HTMLResponse,
    dependencies=[Depends(check_upload_size)],
)
async def create_reply(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Body = "",
    files: Files = None,
    flow_note: Annotated[bool, Form()] = False,
) -> HTMLResponse:
    files = files or []
    # 글 삭제와 답글 작성이 겹쳐도 F-18이 깨지지 않도록 부모 행을 잠근다.
    post, parent, channel, access = await post_context(session, authz, post_id, lock=True)
    reject_mail(channel)
    if parent is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "쓰레드는 1단계만 쓸 수 있습니다.")
    if not can_write_reply(access, post, authz.user.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "답글쓰기 권한이 없습니다.")
    if post.deleted_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "삭제된 글에는 답글을 쓸 수 없습니다.")
    require_content(body, files)
    flow = await load_doc(session, post, channel) if channel.type == "flow" else None
    if flow is not None and post.is_draft:
        raise HTTPException(status.HTTP_409_CONFLICT, "제출한 뒤에 쓰레드를 쓸 수 있습니다.")
    if flow_note and (flow is None or authz.user.id not in await participants(session, flow)):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "추가 내용은 등록자와 담당자만 남길 수 있습니다."
        )
    reply = Post(
        channel_id=channel.id, parent_post_id=post.id, author_id=authz.user.id, body_md=body
    )
    session.add(reply)
    await session.flush()
    await apply_mentions(session, reply, post, channel)
    await store_attachments(session, reply, files)
    if flow_note:
        add_note(session, flow, reply, authz.user)
    if channel.type in TRACKED_TYPES:
        # 답글을 단 사람은 그 앞의 답글도 본 것이다.
        await mark_read(session, authz.user.id, post.id)
    await publish(session, Event("created", channel.id, reply.id, authz.user.id))
    await session.commit()
    return await card(session, authz, reply, post, channel, access)


@router.post("/posts/{post_id}/read", status_code=status.HTTP_204_NO_CONTENT)
async def read_thread(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """쓰레드 창을 연 채로 새 답글을 받으면 브라우저가 부른다. 할 일·소통 쓰레드만 적는다."""
    post, parent, channel, access = await post_context(session, authz, post_id)
    tracked = parent is None and channel.type in TRACKED_TYPES
    if tracked and can_view_replies(access, post, authz.user.id):
        await mark_read(session, authz.user.id, post.id)
        await publish_counts(session, [authz.user.id])
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/posts/{post_id}", response_class=HTMLResponse)
async def post_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> Response:
    """글 하나만 보는 화면. 검색 결과와 문서 보기가 쓴다. 답글은 원글로 보낸다."""
    post, parent, channel, access = await post_context(session, authz, post_id)
    if parent is None and post.deleted_at is not None:
        raise not_found()
    if parent is not None:
        return RedirectResponse(f"/posts/{parent.id}#post-{post.id}", status.HTTP_303_SEE_OTHER)
    if channel.type == "approval":
        return RedirectResponse(f"/approvals/{post.id}", status.HTTP_303_SEE_OTHER)
    if channel.type == "flow":
        return RedirectResponse(f"/flows/{post.id}", status.HTTP_303_SEE_OTHER)
    if channel.type == "task":
        return RedirectResponse(f"/tasks/{post.id}", status.HTTP_303_SEE_OTHER)
    if channel.type == "mail":
        return RedirectResponse(f"/mail/{post.id}", status.HTTP_303_SEE_OTHER)
    if channel.type == "suggest":
        return RedirectResponse(f"/suggest/{post.id}", status.HTTP_303_SEE_OTHER)
    if channel.type == "edoc":
        return RedirectResponse(f"/edoc/{post.id}", status.HTTP_303_SEE_OTHER)
    (view,) = await build_views(session, [post], authz, channel, access)
    if view.compact and view.can_open_thread:
        # 소통 채널의 글은 채널 화면에서 쓰레드 창을 열어 보여 준다.
        return RedirectResponse(
            f"/channels/{channel.id}?thread={post.id}", status.HTTP_303_SEE_OTHER
        )
    return templates.TemplateResponse(
        request,
        "post.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            "channel": channel,
            "v": view,
            "tab": request.query_params.get("tab"),
            "show_thread": can_view_replies(access, post, authz.user.id),
            "live_channel": (await authz.access(channel)).can_enter,
        },
    )


@router.get("/posts/{post_id}/card", response_class=HTMLResponse)
async def post_card(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    post, parent, channel, access = await post_context(session, authz, post_id)
    return await card(session, authz, post, parent, channel, access)


async def editable_view(
    session: AsyncSession,
    authz: Authorizer,
    post_id: int,
    *,
    lock: bool = False,
    deleting: bool = False,
) -> tuple[Post, Post | None, Channel, ChannelAccess]:
    context = await post_context(session, authz, post_id, lock=lock)
    post, parent, channel, access = context
    reject_mail(channel)
    (view,) = await build_views(session, [post], authz, channel, access, parent)
    # F-92, F-93: 업무 기록은 고칠 수 없지만 작성자가 지울 수는 있다.
    # 할 일도 할 일 화면에서 고치고, 지우는 것은 일반 글과 같다(F-17, F-18).
    removable = deleting and (view.work is not None or view.is_task) and view.can_delete_files
    if not (view.can_edit or removable):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "본인 글만 고칠 수 있습니다.")
    return context


@router.get("/posts/{post_id}/edit", response_class=HTMLResponse)
async def edit_form(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    post, *_ = await editable_view(session, authz, post_id)
    has_acks = await session.scalar(
        select(func.count()).select_from(MentionAck).where(MentionAck.post_id == post.id)
    )
    approval = await session.scalar(select(Approval).where(Approval.post_id == post.id))
    channel = await session.get(Channel, post.channel_id)
    document = channel is not None and is_document(post, channel)
    return fragment(
        "partials/post_edit.html",
        post=post,
        has_acks=bool(has_acks),
        approval=approval,
        document=document,
        files=await current_files(session, post.id) if document else [],
    )


async def current_files(session: AsyncSession, post_id: int) -> list[Attachment]:
    return list(
        await session.scalars(
            select(Attachment)
            .where(
                Attachment.post_id == post_id,
                Attachment.deleted_at.is_(None),
                Attachment.removed_version.is_(None),
            )
            .order_by(Attachment.id)
        )
    )


@router.post(
    "/posts/{post_id}/edit",
    response_class=HTMLResponse,
    dependencies=[Depends(check_upload_size)],
)
async def update_post(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Body = "",
    reconfirm: Annotated[bool, Form()] = False,
    title: Annotated[str, Form(max_length=200)] = "",
    files: Files = None,
    # 폼 칸 이름이 remove면 form.remove()를 가려 htmx가 폼을 바꾸지 못한다.
    drop_file: Annotated[list[int] | None, Form()] = None,
) -> HTMLResponse:
    post, parent, channel, access = await editable_view(session, authz, post_id, lock=True)
    # 문서만 새 버전을 올리면서 파일을 빼거나 더할 수 있다. 다른 글은 첨부를 그대로 둔다.
    document = is_document(post, channel)
    uploads = [file for file in files or [] if file.filename] if document else []
    attached = await current_files(session, post.id) if document else []
    dropping = [file for file in attached if file.id in set(drop_file or [])]
    keeping = len(attached) - len(dropping)
    if keeping + len(uploads) > get_settings().max_files_per_post:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"첨부는 {get_settings().max_files_per_post}개까지 가능합니다.",
        )
    if not body.strip() and not (document and keeping + len(uploads)):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "내용을 입력해 주세요.")
    if title.strip():
        approval = await session.scalar(select(Approval).where(Approval.post_id == post.id))
        if approval is not None:
            approval.title = title.strip()
    # 문서는 제목도 버전에 들어간다. 제목만 바꿔도 이전 버전을 남긴다.
    new_title = title.strip() if post.title is not None and title.strip() else post.title
    if body != post.body_md or new_title != post.title or dropping or uploads:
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
                edited_by=authz.user.id,
            )
        )
        # 고친 뒤의 내용이 버전 version + 2가 된다. 이전 버전 화면이 그때의 파일을 보여 준다.
        current = (version or 0) + 2
        for file in dropping:
            file.removed_version = current
        for file in await store_attachments(session, post, uploads):
            file.added_version = current
        post.body_md = body
        post.title = new_title
        post.edited_at = datetime.now(UTC)
        await apply_mentions(session, post, parent, channel)
        if reconfirm:
            await request_reconfirm(session, post, authz.user.id)
        await publish(session, Event("updated", channel.id, post.id, authz.user.id))
    await session.commit()
    return await card(session, authz, post, parent, channel, access)


async def request_reconfirm(session: AsyncSession, post: Post, actor_id: int) -> None:
    """F-26: 작성자가 고른 경우에만 확인했던 사람을 다시 미확인으로 돌린다."""
    reset = list(
        await session.scalars(
            update(MentionAck)
            .where(MentionAck.post_id == post.id, MentionAck.acked_at.is_not(None))
            .values(acked_at=None)
            .returning(MentionAck.user_id)
        )
    )
    if reset:
        record_audit(
            session,
            actor_id=actor_id,
            action="mention.reconfirm",
            target_type="post",
            target_id=post.id,
            user_ids=sorted(reset),
        )
        await publish_counts(session, reset)
        await notify.enqueue(session, "mention_again", post.id, reset, actor_id)


@router.post("/posts/{post_id}/ack", response_class=HTMLResponse)
async def acknowledge(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """누른 시각을 남기고 취소할 수 없다. 같은 글을 두 번 눌러도 처음 시각이 유지된다."""
    post, parent, channel, access = await post_context(session, authz, post_id)
    if post.deleted_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "삭제된 글입니다.")
    target = await session.get(MentionAck, (post.id, authz.user.id))
    if target is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "읽음 확인 대상이 아닙니다.")
    acked = await session.scalar(
        update(MentionAck)
        .where(
            MentionAck.post_id == post.id,
            MentionAck.user_id == authz.user.id,
            MentionAck.acked_at.is_(None),
        )
        .values(acked_at=datetime.now(UTC))
        .returning(MentionAck.user_id)
    )
    if acked is not None:
        record_audit(
            session,
            actor_id=authz.user.id,
            action="mention.ack",
            target_type="post",
            target_id=post.id,
            channel_id=channel.id,
        )
        await publish(session, Event("updated", channel.id, post.id, authz.user.id))
        await publish_counts(session, [authz.user.id])
    await session.commit()
    return await card(session, authz, post, parent, channel, access)


@router.get("/channels/{channel_id}/mention-candidates")
async def mention_candidates(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    q: Annotated[str, Query(max_length=100)] = "",
    post: Annotated[int | None, Query()] = None,
) -> list[dict[str, object]]:
    """F-20 자동완성. 읽기 권한이 없는 사람은 고를 수 없게 표시한다(F-25).

    쓰레드에서는 글 번호를 받아 그 글만 볼 수 있는 사람(검토자, 담당자 등)도 고르게 한다.
    """
    viewers: set[int] = set()
    if post is None:
        channel, _ = await channel_access(session, authz, channel_id)
    else:
        root, _, channel, _ = await post_context(session, authz, post)
        if channel.id != channel_id:
            raise not_found()
        viewers = await document_users(session, channel, root.id)
    users = list(
        await session.scalars(
            select(User)
            .where(
                User.status == "active",
                User.id != authz.user.id,
                User.name.contains(q, autoescape=True),
            )
            .order_by(User.name, User.id)
            .limit(MENTION_CANDIDATES)
        )
    )
    departments = list(
        await session.scalars(
            select(Department)
            .where(Department.name.contains(q, autoescape=True))
            .order_by(Department.name, Department.id)
            .limit(MENTION_CANDIDATES)
        )
    )
    names = [row.name for row in (*users, *departments)]
    same_user_names = set(
        await session.scalars(
            select(User.name)
            .where(User.status == "active", User.name.in_(names))
            .group_by(User.name)
            .having(func.count() > 1)
        )
    )
    same_department_names = set(
        await session.scalars(
            select(Department.name)
            .where(Department.name.in_(names))
            .group_by(Department.name)
            .having(func.count() > 1)
        )
    )
    repeated = same_user_names | same_department_names
    repeated |= {row.name for row in users} & {row.name for row in departments}

    def insert_text(row: User | Department) -> str:
        return f"{row.name}#{row.id}" if row.name in repeated else row.name

    access = await access_for_users(session, channel, [row.id for row in users])
    return [
        *[
            {
                "label": row.name,
                "detail": row.email,
                "insert": insert_text(row),
                "disabled": not (access[row.id].read or row.id in viewers),
            }
            for row in users
        ],
        *[
            {"label": row.name, "detail": "소속", "insert": insert_text(row), "disabled": False}
            for row in departments
        ],
    ][:MENTION_CANDIDATES]


@router.post("/posts/{post_id}/delete", response_class=HTMLResponse)
async def delete_post(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    post, parent, channel, access = await editable_view(
        session, authz, post_id, lock=True, deleting=True
    )
    if is_document(post, channel):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "등록한 문서는 삭제할 수 없습니다.")
    live_replies = await session.scalar(
        select(func.count())
        .select_from(Post)
        .where(Post.parent_post_id == post.id, Post.deleted_at.is_(None))
    )
    if live_replies:
        raise HTTPException(status.HTTP_409_CONFLICT, "답글이 남아 있어 삭제할 수 없습니다.")
    if channel.type == "task" and parent is None and await task_children(session, post.id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "하위 할 일이 남아 있어 삭제할 수 없습니다. 하위부터 지워 주세요.",
        )
    was_pinned = post.pinned_at is not None
    pending = await session.scalars(
        select(MentionAck.user_id).where(
            MentionAck.post_id == post.id, MentionAck.acked_at.is_(None)
        )
    )
    await publish_counts(session, list(pending))
    post.deleted_at = datetime.now(UTC)
    post.deleted_by = authz.user.id
    post.pinned_at = None
    post.pinned_by = None
    record_audit(
        session,
        actor_id=authz.user.id,
        action="post.delete",
        target_type="post",
        target_id=post.id,
        channel_id=channel.id,
    )
    await publish(session, Event("updated", channel.id, post.id, authz.user.id))
    if was_pinned:
        await publish(session, Event("pins", channel.id, post.id, authz.user.id))
    await session.commit()
    return HTMLResponse(REMOVED_HTML)


@router.post("/posts/{post_id}/reactions", response_class=HTMLResponse)
async def toggle_reaction(
    post_id: int, session: SessionDep, authz: AuthzDep, emoji: Annotated[str, Form()]
) -> HTMLResponse:
    post, parent, channel, access = await post_context(session, authz, post_id)
    reject_mail(channel)
    if emoji not in EMOJIS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "지원하지 않는 반응입니다.")
    if not access.can_participate or post.deleted_at is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "읽기 권한자만 반응할 수 있습니다.")
    removed = await session.execute(
        delete(Reaction).where(
            Reaction.post_id == post.id,
            Reaction.user_id == authz.user.id,
            Reaction.emoji == emoji,
        )
    )
    if removed.rowcount == 0:
        # 빠른 연속 클릭이 겹쳐도 기본 키 충돌로 실패하지 않게 한다.
        await session.execute(
            insert(Reaction)
            .values(post_id=post.id, user_id=authz.user.id, emoji=emoji)
            .on_conflict_do_nothing()
        )
    await publish(session, Event("updated", channel.id, post.id, authz.user.id))
    await session.commit()
    return await card(session, authz, post, parent, channel, access)


@router.post("/posts/{post_id}/pin", response_class=HTMLResponse)
async def toggle_pin(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    post, parent, channel, access = await post_context(session, authz, post_id)
    unpinnable = channel.type in ("approval", "flow", "task", *SYSTEM_CHANNEL_TYPES)
    if parent is not None or unpinnable or post.deleted_at is not None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "고정할 수 없는 글입니다.")
    if not await authz.is_manager(channel):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "채널 관리자만 고정할 수 있습니다.")
    # 고정 개수를 동시에 넘지 않도록 채널 행으로 순서를 세운다.
    await session.execute(select(Channel.id).where(Channel.id == channel.id).with_for_update())
    await session.refresh(post)
    if post.pinned_at is None:
        pinned = await session.scalar(
            select(func.count())
            .select_from(Post)
            .where(Post.channel_id == channel.id, Post.pinned_at.is_not(None))
        )
        if (pinned or 0) >= channel.pin_limit:
            raise HTTPException(
                status.HTTP_409_CONFLICT, f"고정은 {channel.pin_limit}개까지 가능합니다."
            )
        post.pinned_at = datetime.now(UTC)
        post.pinned_by = authz.user.id
    else:
        post.pinned_at = None
        post.pinned_by = None
    await publish(session, Event("updated", channel.id, post.id, authz.user.id))
    await publish(session, Event("pins", channel.id, post.id, authz.user.id))
    await session.commit()
    return await card(session, authz, post, parent, channel, access)


@router.get("/channels/{channel_id}/pins", response_class=HTMLResponse)
async def pins(channel_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    channel, access = await channel_access(session, authz, channel_id)
    views = await pinned_views(session, authz, channel, access)
    return fragment("partials/pinned.html", views=views)
