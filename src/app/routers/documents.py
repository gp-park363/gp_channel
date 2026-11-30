import json
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select

from app.core.db import SessionDep
from app.core.deps import AuthzDep, current_user
from app.core.templating import fragment, templates
from app.models import Post
from app.routers.posts import (
    Body,
    Files,
    apply_mentions,
    channel_access,
    check_upload_size,
    is_document,
    not_found,
    post_context,
    require_content,
    store_attachments,
)
from app.routers.schedule import in_modal
from app.services.documents import version_rows
from app.services.navigation import build_navigation
from app.services.permissions import can_view_replies
from app.services.post_views import build_views
from app.services.realtime import Event, publish

router = APIRouter(
    tags=["documents"], include_in_schema=False, dependencies=[Depends(current_user)]
)


@router.get("/channels/{channel_id}/docs/new", response_class=HTMLResponse)
async def new_document(
    request: Request, channel_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    channel, access = await channel_access(session, authz, channel_id)
    if channel.type != "doc" or not access.write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "문서를 올릴 수 없습니다.")
    # 채널 화면에서는 팝업 안에 입력 칸만 그린다. 주소로 열면 전체 화면이다.
    return templates.TemplateResponse(
        request,
        "partials/task_modal.html" if in_modal(request) else "document_new.html",
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "home",
            "channel": channel,
            "form": "partials/doc_form_body.html",
            "heading": "새 문서",
        },
    )


@router.post("/channels/{channel_id}/docs", dependencies=[Depends(check_upload_size)])
async def create_document(
    request: Request,
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Annotated[str, Form(min_length=1, max_length=200)],
    body: Body = "",
    files: Files = None,
) -> Response:
    files = files or []
    channel, access = await channel_access(session, authz, channel_id)
    if channel.type != "doc" or not access.write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "문서를 올릴 수 없습니다.")
    if not title.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "제목을 입력해 주세요.")
    require_content(body, files)
    post = Post(channel_id=channel.id, author_id=authz.user.id, body_md=body, title=title.strip())
    session.add(post)
    await session.flush()
    await apply_mentions(session, post, None, channel)
    await store_attachments(session, post, files)
    await publish(session, Event("created", channel.id, post.id, authz.user.id))
    await session.commit()
    # 채널 화면의 팝업에서 올렸으면 팝업을 닫고 목록에서 새 문서를 펼친다(app.js).
    if urlsplit(request.headers.get("HX-Current-URL", "")).path == f"/channels/{channel.id}":
        saved = {"task-saved": {"id": post.id, "created": True}}
        return Response(headers={"HX-Trigger": json.dumps(saved)})
    return Response(headers={"HX-Redirect": f"/posts/{post.id}"})


@router.get("/posts/{post_id}/revisions")
async def revisions(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """F-41: 이전 버전은 문서 화면의 버전 탭에서 본다. 예전 주소는 그리로 보낸다."""
    post, _, channel, _ = await post_context(session, authz, post_id)
    if not is_document(post, channel):
        raise not_found()
    return RedirectResponse(f"/posts/{post.id}?tab=versions", status.HTTP_303_SEE_OTHER)


@router.get("/posts/{post_id}/detail", response_class=HTMLResponse)
async def detail(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """채널 목록에서 펼치는 문서. 전체 화면과 같은 내용·버전 탭이다."""
    post, _, channel, access = await post_context(session, authz, post_id)
    if not is_document(post, channel) or post.deleted_at is not None:
        raise not_found()
    (view,) = await build_views(session, [post], authz, channel, access)
    return fragment(
        "partials/doc_detail.html",
        v=view,
        show_thread=can_view_replies(access, post, authz.user.id),
    )


@router.get("/posts/{post_id}/versions", response_class=HTMLResponse)
async def versions(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """버전 탭. 탭을 열 때마다 불러 고친 직후에도 최신 버전을 보여 준다. 보기만 한다."""
    post, _, channel, _ = await post_context(session, authz, post_id)
    if not is_document(post, channel) or post.deleted_at is not None:
        raise not_found()
    return fragment("partials/doc_versions.html", rows=await version_rows(session, post))


@router.get("/channels/{channel_id}/docs/same-title", response_class=HTMLResponse)
async def same_title(
    channel_id: int,
    session: SessionDep,
    authz: AuthzDep,
    title: Annotated[str, Query(max_length=200)] = "",
) -> HTMLResponse:
    """새 문서를 쓸 때 같은 제목의 문서가 있으면 알린다. 막지는 않는다."""
    channel, access = await channel_access(session, authz, channel_id)
    if channel.type != "doc" or not access.write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "문서를 올릴 수 없습니다.")
    found = None
    if title.strip():
        query = select(Post).where(
            Post.channel_id == channel.id,
            Post.parent_post_id.is_(None),
            func.lower(func.trim(Post.title)) == title.strip().lower(),
        )
        # 읽기 권한이 없는 사람은 자기 문서만 본다.
        if not access.read:
            query = query.where(Post.author_id == authz.user.id)
        found = await session.scalar(query.order_by(Post.id).limit(1))
    return fragment(
        "partials/doc_same_title.html",
        found=found,
        is_manager=await authz.is_manager(channel),
    )
