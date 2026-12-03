"""메일 화면(mail_channel.md). 보관함, 쓰기, 읽기, 휴지통."""

import json
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import update

from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.deps import AuthzDep, current_user
from app.core.markdown import render_markdown
from app.core.templating import fragment, render_text, templates
from app.models import Channel, Mail, MentionAck, Post
from app.routers.posts import Files, check_upload_size, require_content, store_attachments
from app.services import mail as mails
from app.services import notify
from app.services.audit import record_audit
from app.services.dispatch import copy_files
from app.services.navigation import build_navigation
from app.services.post_views import build_views
from app.services.realtime import publish_counts

router = APIRouter(tags=["mail"], include_in_schema=False, dependencies=[Depends(current_user)])

MAX_BODY_LENGTH = 50_000
Tokens = Annotated[list[str] | None, Form()]


def not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "메일을 찾을 수 없습니다.")


def redirect(url: str) -> Response:
    return Response(headers={"HX-Redirect": url})


# 보관함 목록 오른쪽 쓰레드 창에 연 메일의 버튼은 compact를 함께 보낸다. 그러면 화면을 옮기지 않고
# 창만 새로 그리거나(읽음 확인, 회신, 발송 취소) 그 줄을 목록에서 지우고 창을 닫는다(휴지통).
Compact = Annotated[bool, Form()]


async def detail_response(session, authz, post: Post, answer: str = "") -> HTMLResponse:
    mail = await session.get(Mail, post.id)
    await session.refresh(mail)
    context = await mail_context(session, authz, post, mail, answer)
    return fragment("partials/mail_detail.html", user=authz.user, compact=True, **context)


def leave_list(post_id: int, message: str) -> HTMLResponse:
    """지금 보관함에서 빠진 메일. 쓰레드 창은 비워서 닫고 그 줄은 지운다."""
    return HTMLResponse(
        f'<li id="mail-row-{post_id}" hx-swap-oob="delete"></li>',
        headers={"HX-Trigger": json.dumps({"baro-toast": message})},
    )


async def page(request: Request, authz, template: str, **context) -> HTMLResponse:
    session = authz.session
    return templates.TemplateResponse(
        request,
        template,
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "mail",
            "root_tab": True,
            "boxes": mails.BOXES,
            "box_counts": await mails.box_counts(session, authz.user.id),
            **context,
        },
    )


@router.get("/mail", response_class=HTMLResponse)
async def inbox(
    request: Request,
    session: SessionDep,
    authz: AuthzDep,
    q: Annotated[str, Query(max_length=100)] = "",
    unread: Annotated[bool, Query()] = False,
    ack: Annotated[bool, Query()] = False,
    page_no: Annotated[int, Query(alias="page", ge=1)] = 1,
) -> HTMLResponse:
    return await show_box(request, session, authz, "inbox", q, unread, ack, page_no)


async def show_box(
    request: Request,
    session,
    authz,
    box: str,
    q: str,
    unread: bool,
    ack: bool,
    page_no: int,
) -> HTMLResponse:
    rows, has_more = await mails.list_box(
        session,
        authz.user.id,
        box,
        q=q,
        unread_only=unread and box != "drafts",
        ack_only=ack and box == "inbox",
        page=page_no,
    )
    return await page(
        request,
        authz,
        "mail_box.html",
        box=box,
        rows=rows,
        has_more=has_more,
        page_no=page_no,
        q=q,
        unread=unread,
        ack=ack,
    )


def box_route(box: str):
    async def show(
        request: Request,
        session: SessionDep,
        authz: AuthzDep,
        q: Annotated[str, Query(max_length=100)] = "",
        unread: Annotated[bool, Query()] = False,
        page_no: Annotated[int, Query(alias="page", ge=1)] = 1,
    ) -> HTMLResponse:
        return await show_box(request, session, authz, box, q, unread, False, page_no)

    return show


# /mail/{post_id}보다 먼저 맞아야 하므로 보관함 경로는 따로 등록한다.
for _box in ("sent", "drafts", "trash"):
    router.add_api_route(
        f"/mail/{_box}", box_route(_box), methods=["GET"], response_class=HTMLResponse
    )


@router.get("/mail/people")
async def people(
    session: SessionDep, authz: AuthzDep, q: Annotated[str, Query(max_length=100)] = ""
) -> list[dict[str, object]]:
    return await mails.search_targets(session, q, authz.user.id)


@router.get("/mail/new", response_class=HTMLResponse)
async def new_mail(
    request: Request,
    session: SessionDep,
    authz: AuthzDep,
    draft: Annotated[int | None, Query()] = None,
    forward: Annotated[int | None, Query()] = None,
    rewrite: Annotated[int | None, Query()] = None,
) -> HTMLResponse:
    """draft는 임시저장 이어 쓰기, forward는 전달, rewrite는 발송 취소한 메일 다시 쓰기다."""
    form = mails.DraftForm()
    source: tuple[str, Post] | None = None
    files = []
    if draft is not None:
        post = await mails.load_draft(session, draft, authz.user.id)
        if post is None:
            raise not_found()
        form = await mails.draft_form(session, post)
    elif forward is not None or rewrite is not None:
        kind = "forward" if forward is not None else "rewrite"
        try:
            post, files = await mails.source_mail(session, authz, forward or rewrite, kind)
        except mails.MailError as error:
            raise not_found() from error
        form = (
            await mails.forward_form(session, post)
            if kind == "forward"
            else await mails.draft_form(session, post)
        )
        source = (kind, post)
    return await page(
        request,
        authz,
        "mail_new.html",
        box="new",
        form=form,
        draft_id=draft,
        source=source,
        source_files=files,
    )


@router.post("/mail", dependencies=[Depends(check_upload_size)])
async def write(
    session: SessionDep,
    authz: AuthzDep,
    title: Annotated[str, Form(max_length=200)] = "",
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
    to: Tokens = None,
    cc: Tokens = None,
    ack: Tokens = None,
    ack_all_to: Annotated[bool, Form()] = False,
    action: Annotated[str, Form(pattern="^(send|draft)$")] = "send",
    draft_id: Annotated[int | None, Form()] = None,
    source_post_id: Annotated[int | None, Form()] = None,
    source_kind: Annotated[str, Form(pattern="^(forward|rewrite)$")] = "forward",
    source_files: Annotated[list[int] | None, Form()] = None,
    files: Files = None,
) -> Response:
    """보내기와 임시저장. 받는 사람의 소속은 이때의 명단으로 펼쳐 고정한다."""
    me = authz.user
    send = action == "send"
    draft = None
    if draft_id is not None:
        draft = await mails.load_draft(session, draft_id, me.id)
        if draft is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "이미 보냈거나 지운 임시저장입니다.")
    try:
        recipients = await mails.resolve(session, me.id, to or [], cc or [], ack or [], ack_all_to)
        channel = await mails.mail_channel(session, me.id)
        post = await mails.write_mail(
            session,
            channel,
            me,
            title=title,
            body=body,
            recipients=recipients,
            send=send,
            draft=draft,
        )
        copies = []
        if source_post_id is not None:
            # 전달과 다시 쓰기는 고른 첨부를 이 메일의 파일로 복사한다. 원본과 따로 보존된다.
            source, available = await mails.source_mail(session, authz, source_post_id, source_kind)
            wanted = set(source_files or [])
            copies = [row for row in available if row.id in wanted]
            if len(copies) != len(wanted):
                raise mails.MailError("원 메일의 첨부만 고를 수 있습니다.")
            if source_kind == "forward":
                await session.execute(
                    update(Mail).where(Mail.post_id == post.id).values(forward_of_post_id=source.id)
                )
    except mails.MailError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    uploads = [file for file in files or [] if file.filename]
    if len(copies) + len(uploads) > get_settings().max_files_per_post:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"첨부는 {get_settings().max_files_per_post}개까지 가능합니다.",
        )
    await copy_files(session, copies, post.id)
    await store_attachments(session, post, uploads)
    if send:
        await notify.enqueue(session, "mail", post.id, recipients.everyone, me.id)
        await notify.enqueue(session, "mention", post.id, recipients.ack, me.id)
        await publish_counts(session, recipients.everyone)
    await session.commit()
    return redirect(f"/mail/{post.id}" if send else "/mail/drafts")


async def visible_mail(session, authz, post_id: int) -> tuple[Post, Mail]:
    """볼 수 없는 메일은 있는지도 알리지 않는다. 임시저장은 쓰기 화면으로 보낸다."""
    post = await session.get(Post, post_id)
    mail = await session.get(Mail, post_id)
    if post is None or mail is None or post.parent_post_id is not None:
        raise not_found()
    if mail.sent_at is None:
        return post, mail
    if await authz.mail_role(post.id) is None:
        raise not_found()
    return post, mail


async def mail_context(session, authz, post: Post, mail: Mail, answer: str = "") -> dict:
    """메일 한 통을 그릴 값. 열면 수신 확인과 읽음을 남긴다.

    answer=sender는 보낸 사람에게, answer=회신 번호는 그 특정인 회신의 사람들에게 답한다.
    """
    me = authz.user.id
    box = await mails.my_box(session, post.id, me)
    if box is None:
        raise not_found()
    if await mails.mark_read(session, post, box, me):
        await publish_counts(session, [me])
        await session.commit()
        await session.refresh(box)
    channel = await session.get(Channel, post.channel_id)
    access = await authz.post_access(channel, post, None)
    (view,) = await build_views(session, [post], authz, channel, access)
    people = await mails.participants(session, post.id)
    is_sender = box.role == "from"
    mine = next((person for person in people if person.user_id == me), None)
    replies = await mails.visible_replies(session, post, me)
    answer_ids: list[int] = []
    if answer == "sender" and post.author_id != me:
        answer_ids = [post.author_id]
    elif answer.isdigit():
        answer_ids = next((row.answer_ids for row in replies if row.post.id == int(answer)), [])
    return {
        "box": "trash" if box.trashed_at else ("sent" if is_sender else "inbox"),
        "post": post,
        "mail": mail,
        "my": box,
        "view": view,
        "body_html": render_markdown(post.body_md),
        "people": people,
        "is_sender": is_sender,
        "can_ack": mine is not None and mine.ack == "pending",
        "can_recall": is_sender and mails.can_recall(mail, people),
        "original": mail.forward_of_post_id
        if mail.forward_of_post_id and await authz.mail_role(mail.forward_of_post_id)
        else None,
        "replies": replies,
        "can_reply": mail.recalled_at is None,
        "answer_people": await mails.picker_rows(session, answer_ids),
    }


@router.get("/mail/{post_id}", response_class=HTMLResponse)
async def read(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    answer: Annotated[str, Query(max_length=20)] = "",
) -> Response:
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None:
        if post.author_id != authz.user.id or post.deleted_at is not None:
            raise not_found()
        return RedirectResponse(f"/mail/new?draft={post.id}", status.HTTP_303_SEE_OTHER)
    context = await mail_context(session, authz, post, mail, answer)
    return await page(request, authz, "mail.html", **context)


@router.get("/mail/{post_id}/detail", response_class=HTMLResponse)
async def detail(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    answer: Annotated[str, Query(max_length=20)] = "",
) -> HTMLResponse:
    """보관함 목록에서 고른 메일을 오른쪽 쓰레드 창에 연다. answer는 전체 화면과 같다."""
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None:
        raise not_found()
    return await detail_response(session, authz, post, answer)


@router.get("/mail/{post_id}/replies", response_class=HTMLResponse)
async def replies_list(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    compact: Annotated[bool, Query()] = False,
) -> HTMLResponse:
    """열린 메일 화면의 회신 목록만 다시 그린다. 회신 입력란에 쓰던 글은 건드리지 않는다.

    화면에 보이는 회신까지 읽은 것으로 하고, 목록 줄의 회신 수도 함께 맞춘다.
    """
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None:
        raise not_found()
    me = authz.user.id
    box = await mails.my_box(session, post.id, me)
    if box is None:
        raise not_found()
    if await mails.mark_read(session, post, box, me):
        await publish_counts(session, [me])
        await session.commit()
    replies = await mails.visible_replies(session, post, me)
    html = render_text(
        "partials/mail_replies_list.html",
        post=post,
        replies=replies,
        can_reply=mail.recalled_at is None,
        compact=compact,
    )
    count = f"💬 회신 {len(replies)}" if replies else ""
    oob = f'<span id="mail-replies-{post.id}" class="muted" hx-swap-oob="true">{count}</span>'
    return HTMLResponse(html + oob)


@router.get("/mail/{post_id}/people")
async def reply_people(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    q: Annotated[str, Query(max_length=100)] = "",
) -> list[dict[str, object]]:
    """특정인 회신의 대상 후보. 이 메일의 참여자 안에서만 찾는다."""
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None:
        raise not_found()
    return await mails.reply_people(session, post.id, authz.user.id, q)


@router.post("/mail/{post_id}/replies", dependencies=[Depends(check_upload_size)])
async def reply(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
    target: Tokens = None,
    files: Files = None,
    compact: Compact = False,
) -> Response:
    """대상이 없으면 전체 회신, 있으면 특정인 회신이다(mail_channel.md 6절)."""
    files = files or []
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None or mail.recalled_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "발송 취소한 메일에는 회신할 수 없습니다.")
    require_content(body, files)
    try:
        users, departments = mails.parse_tokens(target or [])
        if departments:
            raise mails.MailError("회신 대상에는 소속을 쓸 수 없습니다.")
        row, notified = await mails.write_reply(session, post, authz.user, body, users)
    except mails.MailError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(error)) from error
    await store_attachments(session, row, files)
    await notify.enqueue(session, "mail_reply", row.id, notified, authz.user.id)
    await publish_counts(session, notified | {authz.user.id})
    await session.commit()
    if compact:
        return await detail_response(session, authz, post)
    return redirect(f"/mail/{post.id}#post-{row.id}")


@router.post("/mail/{post_id}/ack")
async def acknowledge(
    post_id: int, session: SessionDep, authz: AuthzDep, compact: Compact = False
) -> Response:
    """확인 요청에 답한다. 채널 글의 읽음 확인과 같이 누른 시각을 남기고 취소할 수 없다."""
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None or mail.recalled_at is not None:
        raise not_found()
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
            channel_id=post.channel_id,
        )
        await publish_counts(session, [authz.user.id])
    await session.commit()
    if compact:
        return await detail_response(session, authz, post)
    return redirect(f"/mail/{post.id}")


@router.post("/mail/{post_id}/recall")
async def recall(
    post_id: int, session: SessionDep, authz: AuthzDep, compact: Compact = False
) -> Response:
    """보낸 지 1시간 이내이고 아무도 열지 않았을 때만 된다. 감사 로그에는 번호만 남긴다."""
    post, _ = await visible_mail(session, authz, post_id)
    try:
        receivers = await mails.recall(session, post, authz.user.id)
    except mails.MailError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    record_audit(
        session,
        actor_id=authz.user.id,
        action="mail.recall",
        target_type="post",
        target_id=post.id,
    )
    await publish_counts(session, receivers | {authz.user.id})
    await session.commit()
    if compact:
        return await detail_response(session, authz, post)
    return redirect(f"/mail/{post.id}")


@router.post("/mail/{post_id}/trash")
async def trash(
    post_id: int, session: SessionDep, authz: AuthzDep, compact: Compact = False
) -> Response:
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None:
        raise not_found()
    if await mails.set_trashed(session, post.id, authz.user.id, True):
        await publish_counts(session, [authz.user.id])
    await session.commit()
    if compact:
        return leave_list(post.id, "휴지통으로 옮겼습니다.")
    return redirect("/mail/trash")


@router.post("/mail/{post_id}/restore")
async def restore(
    post_id: int, session: SessionDep, authz: AuthzDep, compact: Compact = False
) -> Response:
    post, mail = await visible_mail(session, authz, post_id)
    if mail.sent_at is None:
        raise not_found()
    if await mails.set_trashed(session, post.id, authz.user.id, False):
        await publish_counts(session, [authz.user.id])
    await session.commit()
    if compact:
        return leave_list(post.id, "휴지통에서 되돌렸습니다.")
    return redirect(f"/mail/{post.id}")


@router.post("/mail/drafts/{post_id}/delete")
async def delete_draft(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """보내지 않은 글이므로 휴지통 대신 지운다. 행은 지운 표시만 한다."""
    post = await mails.load_draft(session, post_id, authz.user.id)
    if post is None:
        raise not_found()
    post.deleted_at = datetime.now(UTC)
    post.deleted_by = authz.user.id
    await session.commit()
    return redirect("/mail/drafts")
