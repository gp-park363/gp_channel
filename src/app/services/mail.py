"""메일 보내기와 보관함(mail_channel.md).

메일은 메일 채널의 최상위 글이고, 메일마다 mail_box에 참여자와 그 사람의 보관함 상태를 둔다.
권한은 permissions.py가 판정한다. 여기서는 명단을 만들고 보관함을 조회한다.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.markdown import render_markdown
from app.core.templating import LOCAL_TZ
from app.models import (
    Attachment,
    Channel,
    Department,
    Mail,
    MailBox,
    MailReplyTarget,
    MentionAck,
    Post,
    User,
    WorkspaceGroup,
)
from app.services.approvals import primary_departments, search_people
from app.services.mentions import _department_members
from app.services.permissions import mail_participants, reply_targets

MAIL_NAME = "메일"
# 메일 그룹과 채널을 처음 만들 때 두 요청이 겹치지 않게 잡는 잠금 번호
CREATE_LOCK = 7_330_001
PAGE_SIZE = 50
RECALL_WINDOW = timedelta(hours=1)
BOXES = {"inbox": "받은 메일함", "sent": "보낸 메일함", "drafts": "임시 보관함", "trash": "휴지통"}


class MailError(Exception):
    pass


async def find_mail_channel(session: AsyncSession) -> Channel | None:
    return await session.scalar(select(Channel).where(Channel.type == "mail").limit(1))


async def mail_channel(session: AsyncSession, user_id: int) -> Channel:
    """메일 채널은 하나다. 없으면 처음 쓰는 사람이 시스템 그룹과 함께 만든다."""
    channel = await find_mail_channel(session)
    if channel is not None:
        return channel
    await session.execute(select(func.pg_advisory_xact_lock(CREATE_LOCK)))
    channel = await find_mail_channel(session)
    if channel is not None:
        return channel
    group = WorkspaceGroup(name=MAIL_NAME, created_by=user_id, is_system=True)
    session.add(group)
    await session.flush()
    channel = Channel(group_id=group.id, type="mail", name=MAIL_NAME, pin_limit=0)
    session.add(channel)
    await session.flush()
    return channel


# 받는 사람·참조 칸은 사람(u:번호)과 소속(d:번호)을 함께 받는다.
def parse_tokens(values: Iterable[str]) -> tuple[set[int], set[int]]:
    found: dict[str, set[int]] = {"u": set(), "d": set()}
    for value in values:
        kind, _, number = value.partition(":")
        if kind not in found or not number.isdigit():
            raise MailError("받는 사람을 다시 골라 주세요.")
        found[kind].add(int(number))
    return found["u"], found["d"]


async def expand(session: AsyncSession, values: Iterable[str]) -> set[int]:
    """소속은 하위 소속까지 펼친다. 비활성 사용자는 뺀다. 지금의 명단으로 고정된다."""
    user_ids, department_ids = parse_tokens(values)
    found = set(
        await session.scalars(select(User.id).where(User.id.in_(user_ids), User.status == "active"))
    )
    if len(found) != len(user_ids):
        raise MailError("받을 수 없는 사람이 있습니다. 다시 골라 주세요.")
    if department_ids:
        known = set(
            await session.scalars(select(Department.id).where(Department.id.in_(department_ids)))
        )
        if known != department_ids:
            raise MailError("없는 소속이 있습니다. 다시 골라 주세요.")
        for members in (await _department_members(session, department_ids)).values():
            found |= members
    return found


@dataclass
class Recipients:
    to: set[int]
    cc: set[int]
    ack: set[int]

    @property
    def everyone(self) -> set[int]:
        return self.to | self.cc


async def resolve(
    session: AsyncSession,
    sender_id: int,
    to: Sequence[str],
    cc: Sequence[str],
    ack: Sequence[str],
    ack_all_to: bool,
) -> Recipients:
    """받는 사람과 참조에 모두 있으면 받는 사람으로 둔다. 보낸 사람은 넣지 않는다.

    확인 요청은 받는 사람·참조 안에서만 받는다.
    """
    to_ids = await expand(session, to) - {sender_id}
    cc_ids = await expand(session, cc) - to_ids - {sender_id}
    everyone = to_ids | cc_ids
    ack_ids = (await expand(session, ack)) & everyone
    if ack_all_to:
        ack_ids |= to_ids
    return Recipients(to_ids, cc_ids, ack_ids)


async def write_mail(
    session: AsyncSession,
    channel: Channel,
    sender: User,
    *,
    title: str,
    body: str,
    recipients: Recipients,
    send: bool,
    draft: Post | None = None,
) -> Post:
    """보내거나 임시저장한다. 임시저장한 메일을 다시 쓰면 같은 글을 고친다."""
    title = title.strip()
    if not title:
        raise MailError("제목을 입력해 주세요.")
    if send and not recipients.to:
        raise MailError("받는 사람을 한 명 이상 골라 주세요.")
    now = datetime.now(UTC)
    if draft is None:
        post = Post(
            channel_id=channel.id, author_id=sender.id, title=title, body_md=body, is_draft=True
        )
        session.add(post)
        await session.flush()
        session.add(Mail(post_id=post.id))
    else:
        post = draft
        post.title = title
        post.body_md = body
        post.edited_at = now
        await session.execute(delete(MailBox).where(MailBox.post_id == post.id))
        await session.execute(delete(MentionAck).where(MentionAck.post_id == post.id))
    rows = [MailBox(post_id=post.id, user_id=sender.id, role="from", last_read_post_id=post.id)]
    rows += [MailBox(post_id=post.id, user_id=user_id, role="to") for user_id in recipients.to]
    rows += [MailBox(post_id=post.id, user_id=user_id, role="cc") for user_id in recipients.cc]
    session.add_all(rows)
    # 임시저장 동안의 확인 요청도 행으로 둔다. 대상자에게는 보낸 뒤에야 보인다.
    session.add_all(MentionAck(post_id=post.id, user_id=user_id) for user_id in recipients.ack)
    if send:
        post.is_draft = False
        post.created_at = now
        await session.execute(update(Mail).where(Mail.post_id == post.id).values(sent_at=now))
    await session.flush()
    return post


async def load_draft(session: AsyncSession, post_id: int, user_id: int) -> Post | None:
    return await session.scalar(
        select(Post)
        .join(Mail, Mail.post_id == Post.id)
        .where(
            Post.id == post_id,
            Post.author_id == user_id,
            Post.is_draft.is_(True),
            Post.deleted_at.is_(None),
            Mail.sent_at.is_(None),
        )
        .with_for_update(of=Post)
    )


@dataclass(frozen=True)
class Person:
    id: int
    name: str
    department: str = ""


@dataclass
class DraftForm:
    """쓰기 화면을 다시 채우는 값. 사람 고르기 칸이 쓰는 모양이다."""

    title: str = ""
    body: str = ""
    to: list[dict[str, object]] = field(default_factory=list)
    cc: list[dict[str, object]] = field(default_factory=list)
    ack: list[dict[str, object]] = field(default_factory=list)


async def picker_rows(session: AsyncSession, user_ids: Iterable[int]) -> list[dict[str, object]]:
    ids = list(user_ids)
    if not ids:
        return []
    departments = await primary_departments(session, ids)
    users = await session.scalars(select(User).where(User.id.in_(ids)).order_by(User.name))
    return [
        {
            "id": f"u:{user.id}",
            "name": user.name,
            "email": user.email,
            "department": departments.get(user.id, ""),
        }
        for user in users
    ]


async def draft_form(session: AsyncSession, post: Post) -> DraftForm:
    boxes = list(await session.scalars(select(MailBox).where(MailBox.post_id == post.id)))
    acks = await session.scalars(select(MentionAck.user_id).where(MentionAck.post_id == post.id))
    return DraftForm(
        title=post.title or "",
        body=post.body_md,
        to=await picker_rows(session, [box.user_id for box in boxes if box.role == "to"]),
        cc=await picker_rows(session, [box.user_id for box in boxes if box.role == "cc"]),
        ack=await picker_rows(session, acks),
    )


async def search_targets(session: AsyncSession, query: str, me: int) -> list[dict[str, object]]:
    """받는 사람 칸의 검색. 사람과 소속을 함께 찾는다. 소속은 펼칠 인원수를 보여 준다."""
    people = [{**row, "id": f"u:{row['id']}"} for row in await search_people(session, query, [me])]
    if not query.strip():
        return people
    departments = list(
        await session.scalars(
            select(Department)
            .where(Department.name.contains(query, autoescape=True))
            .order_by(Department.name)
            .limit(8)
        )
    )
    members = await _department_members(session, {department.id for department in departments})
    return [
        {
            "id": f"d:{department.id}",
            "name": f"@{department.name}",
            "department": f"소속 {len(members.get(department.id, set()))}명",
        }
        for department in departments
    ] + people


# 보관함 ---------------------------------------------------------------------------------------


def _visible_reply(reply, me: int):
    """특정인 회신은 쓴 사람과 대상만 본다. 지운 회신은 세지 않는다."""
    target = aliased(MailReplyTarget)
    return and_(
        reply.deleted_at.is_(None),
        or_(
            ~exists().where(target.post_id == reply.id),
            reply.author_id == me,
            exists().where(target.post_id == reply.id, target.user_id == me),
        ),
    )


def _reply_columns(me: int):
    """(마지막으로 볼 수 있는 회신, 남이 쓴 마지막 회신, 볼 수 있는 회신 수)"""
    reply = aliased(Post)
    visible = and_(reply.parent_post_id == Post.id, _visible_reply(reply, me))
    latest = select(func.max(reply.id)).where(visible).correlate(Post).scalar_subquery()
    latest_other = (
        select(func.max(reply.id))
        .where(visible, reply.author_id != me)
        .correlate(Post)
        .scalar_subquery()
    )
    count = select(func.count(reply.id)).where(visible).correlate(Post).scalar_subquery()
    return latest, latest_other, count


def _unread(latest_other):
    return func.greatest(Post.id, func.coalesce(latest_other, 0)) > MailBox.last_read_post_id


def _box_filter(box: str):
    received = MailBox.role.in_(("to", "cc"))
    sent = Mail.sent_at.is_not(None)
    alive = or_(Mail.recalled_at.is_(None), MailBox.role == "from")
    if box == "inbox":
        return and_(received, sent, Mail.recalled_at.is_(None), MailBox.trashed_at.is_(None))
    if box == "sent":
        return and_(MailBox.role == "from", sent, MailBox.trashed_at.is_(None))
    if box == "drafts":
        return and_(MailBox.role == "from", Mail.sent_at.is_(None), Post.deleted_at.is_(None))
    if box == "trash":
        return and_(sent, alive, MailBox.trashed_at.is_not(None))
    raise ValueError(box)


def readable_mail(post_id, me: int):
    """보낸 메일 중 내가 참여자인 것. 발송 취소한 메일은 보낸 사람만 남는다."""
    return exists().where(
        MailBox.post_id == post_id,
        MailBox.user_id == me,
        Mail.post_id == post_id,
        Mail.sent_at.is_not(None),
        or_(Mail.recalled_at.is_(None), MailBox.role == "from"),
    )


def search_condition(me: int, parent):
    """통합 검색에 넣을 메일 조건. 메일은 참여자만, 회신은 볼 수 있는 것만 나온다."""
    return or_(
        and_(Post.parent_post_id.is_(None), readable_mail(Post.id, me)),
        and_(
            Post.parent_post_id.is_not(None),
            readable_mail(parent.id, me),
            _visible_reply(Post, me),
        ),
    )


@dataclass
class MailRow:
    post: Post
    mail: Mail
    box: MailBox
    author_name: str
    reply_count: int
    unread: bool
    has_files: bool
    ack_pending: bool
    # 보낸 메일함과 임시 보관함은 받는 사람을 보여 준다.
    recipients: str = ""

    @property
    def recalled(self) -> bool:
        return self.mail.recalled_at is not None


async def list_box(
    session: AsyncSession,
    me: int,
    box: str,
    *,
    q: str = "",
    unread_only: bool = False,
    ack_only: bool = False,
    page: int = 1,
) -> tuple[list[MailRow], bool]:
    latest, latest_other, count = _reply_columns(me)
    unread = _unread(latest_other)
    pending_ack = exists().where(
        MentionAck.post_id == Post.id, MentionAck.user_id == me, MentionAck.acked_at.is_(None)
    )
    has_files = exists().where(Attachment.post_id == Post.id, Attachment.deleted_at.is_(None))
    query = (
        select(Post, Mail, MailBox, User.name, count, unread, has_files, pending_ack)
        .join(Mail, Mail.post_id == Post.id)
        .join(MailBox, and_(MailBox.post_id == Post.id, MailBox.user_id == me))
        .join(User, User.id == Post.author_id)
        .where(_box_filter(box))
    )
    if q.strip():
        query = query.where(
            or_(
                Post.title.contains(q.strip(), autoescape=True),
                Post.body_md.contains(q.strip(), autoescape=True),
            )
        )
    if unread_only:
        query = query.where(unread)
    if ack_only:
        query = query.where(pending_ack)
    order = {
        "inbox": func.coalesce(latest, Post.id).desc(),
        "sent": Mail.sent_at.desc(),
        "drafts": func.coalesce(Post.edited_at, Post.created_at).desc(),
        "trash": MailBox.trashed_at.desc(),
    }[box]
    page = max(page, 1)
    rows = (
        await session.execute(
            query.order_by(order, Post.id.desc())
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1)
        )
    ).all()
    has_more = len(rows) > PAGE_SIZE
    result = [
        MailRow(
            post=post,
            mail=mail,
            box=mail_box,
            author_name=name,
            reply_count=replies or 0,
            unread=bool(is_unread) and box != "drafts",
            has_files=bool(files),
            ack_pending=bool(ack) and box != "drafts",
        )
        for post, mail, mail_box, name, replies, is_unread, files, ack in rows[:PAGE_SIZE]
    ]
    await _fill_recipients(session, [row for row in result if row.box.role == "from"])
    return result, has_more


async def _fill_recipients(session: AsyncSession, rows: list[MailRow]) -> None:
    if not rows:
        return
    names: dict[int, list[str]] = {}
    for post_id, name in await session.execute(
        select(MailBox.post_id, User.name)
        .join(User, User.id == MailBox.user_id)
        .where(MailBox.post_id.in_([row.post.id for row in rows]), MailBox.role == "to")
        .order_by(User.name)
    ):
        names.setdefault(post_id, []).append(name)
    for row in rows:
        people = names.get(row.post.id, [])
        row.recipients = (
            f"{people[0]} 외 {len(people) - 1}명" if len(people) > 1 else "".join(people)
        ) or "받는 사람 없음"


async def unread_count(session: AsyncSession, me: int) -> int:
    """받은 메일함과 보낸 메일함의 안 읽은 메일 수. 휴지통은 세지 않는다."""
    _, latest_other, _ = _reply_columns(me)
    return (
        await session.scalar(
            select(func.count())
            .select_from(Post)
            .join(Mail, Mail.post_id == Post.id)
            .join(MailBox, and_(MailBox.post_id == Post.id, MailBox.user_id == me))
            .where(or_(_box_filter("inbox"), _box_filter("sent")), _unread(latest_other))
        )
    ) or 0


async def activity_marker(session: AsyncSession, me: int) -> int:
    """내가 볼 수 있는 메일과 회신 중 가장 큰 글 번호. 바뀌면 열린 메일 화면을 새로 그린다.

    번호만 보내므로 내용은 드러나지 않는다. 발송 취소로 메일이 빠져도 바뀔 수 있다.
    """
    reply = aliased(Post)
    readable = readable_mail(Post.id, me)
    root = await session.scalar(select(func.max(Post.id)).where(readable))
    latest = await session.scalar(
        select(func.max(reply.id))
        .join(Post, Post.id == reply.parent_post_id)
        .where(readable, _visible_reply(reply, me))
    )
    return max(root or 0, latest or 0)


async def box_counts(session: AsyncSession, me: int) -> dict[str, int]:
    """보관함 이름 옆의 숫자. 받은 메일함은 안 읽은 수, 임시 보관함은 전체 수다."""
    _, latest_other, _ = _reply_columns(me)
    base = (
        select(func.count())
        .select_from(Post)
        .join(Mail, Mail.post_id == Post.id)
        .join(MailBox, and_(MailBox.post_id == Post.id, MailBox.user_id == me))
    )
    inbox = await session.scalar(base.where(_box_filter("inbox"), _unread(latest_other)))
    sent = await session.scalar(base.where(_box_filter("sent"), _unread(latest_other)))
    drafts = await session.scalar(base.where(_box_filter("drafts")))
    return {"inbox": inbox or 0, "sent": sent or 0, "drafts": drafts or 0, "trash": 0}


# 메일 한 통 ------------------------------------------------------------------------------------


@dataclass
class Participant:
    user_id: int
    name: str
    department: str
    role: str
    opened_at: datetime | None
    ack: str = ""  # "", "pending", "done"


async def participants(session: AsyncSession, post_id: int) -> list[Participant]:
    rows = list(
        await session.execute(
            select(MailBox, User.name)
            .join(User, User.id == MailBox.user_id)
            .where(MailBox.post_id == post_id)
            .order_by(MailBox.role.desc(), User.name)
        )
    )
    acks = dict(
        (
            await session.execute(
                select(MentionAck.user_id, MentionAck.acked_at).where(MentionAck.post_id == post_id)
            )
        ).all()
    )
    departments = await primary_departments(session, [box.user_id for box, _ in rows])
    order = {"from": 0, "to": 1, "cc": 2}
    people = [
        Participant(
            user_id=box.user_id,
            name=name,
            department=departments.get(box.user_id, ""),
            role=box.role,
            opened_at=box.opened_at,
            ack=("done" if acks[box.user_id] else "pending") if box.user_id in acks else "",
        )
        for box, name in rows
    ]
    return sorted(people, key=lambda person: (order[person.role], person.name))


async def my_box(session: AsyncSession, post_id: int, me: int) -> MailBox | None:
    return await session.scalar(
        select(MailBox).where(MailBox.post_id == post_id, MailBox.user_id == me)
    )


async def mark_read(session: AsyncSession, post: Post, box: MailBox, me: int) -> bool:
    """열면 수신 확인을 남기고 볼 수 있는 마지막 회신까지 읽은 것으로 한다. 바뀌면 True."""
    reply = aliased(Post)
    latest = await session.scalar(
        select(func.max(reply.id)).where(reply.parent_post_id == post.id, _visible_reply(reply, me))
    )
    last = max(post.id, latest or 0)
    changed = False
    if box.role != "from" and box.opened_at is None:
        # 발송 취소와 겹치면 먼저 처리된 쪽만 성립한다. 메일 행을 잡아 순서를 세우고,
        # 잡은 뒤의 새 문장에서 취소 여부를 다시 본다(recall과 같은 순서).
        await session.execute(
            select(Mail.post_id).where(Mail.post_id == post.id).with_for_update(read=True)
        )
        result = await session.execute(
            update(MailBox)
            .where(
                MailBox.post_id == post.id,
                MailBox.user_id == me,
                MailBox.opened_at.is_(None),
                exists().where(Mail.post_id == post.id, Mail.recalled_at.is_(None)),
            )
            .values(opened_at=func.now())
        )
        changed = result.rowcount > 0
    if box.last_read_post_id < last:
        await session.execute(
            update(MailBox)
            .where(MailBox.post_id == post.id, MailBox.user_id == me)
            .values(last_read_post_id=func.greatest(MailBox.last_read_post_id, last))
        )
        changed = True
    return changed


async def set_trashed(session: AsyncSession, post_id: int, me: int, trashed: bool) -> bool:
    """휴지통은 내 보관함 상태만 바꾼다. 원본과 다른 참여자의 메일은 그대로다."""
    result = await session.execute(
        update(MailBox)
        .where(
            MailBox.post_id == post_id,
            MailBox.user_id == me,
            MailBox.trashed_at.is_(None) if trashed else MailBox.trashed_at.is_not(None),
        )
        .values(trashed_at=func.now() if trashed else None)
    )
    return result.rowcount > 0


# 회신 ------------------------------------------------------------------------------------------


@dataclass
class ReplyView:
    post: Post
    author_name: str
    body_html: str
    attachments: list[Attachment]
    # 특정인 회신의 대상 이름. 비어 있으면 전체 회신이다.
    target_names: list[str]
    # "이 회신에 답하기"가 채울 대상: 쓴 사람과 대상에서 나를 뺀 사람
    answer_ids: list[int]


async def visible_replies(session: AsyncSession, post: Post, me: int) -> list[ReplyView]:
    reply = aliased(Post)
    replies = list(
        await session.scalars(
            select(reply)
            .where(reply.parent_post_id == post.id, _visible_reply(reply, me))
            .order_by(reply.id)
        )
    )
    if not replies:
        return []
    ids = [row.id for row in replies]
    targets = await reply_targets(session, ids)
    names = dict(
        (
            await session.execute(
                select(User.id, User.name).where(
                    User.id.in_(
                        {row.author_id for row in replies}
                        | {user_id for group in targets.values() for user_id in group}
                    )
                )
            )
        ).all()
    )
    files: dict[int, list[Attachment]] = {}
    for attachment in await session.scalars(
        select(Attachment)
        .where(Attachment.post_id.in_(ids), Attachment.deleted_at.is_(None))
        .order_by(Attachment.id)
    ):
        files.setdefault(attachment.post_id, []).append(attachment)
    views = []
    for row in replies:
        group = targets.get(row.id, set())
        views.append(
            ReplyView(
                post=row,
                author_name=names.get(row.author_id, ""),
                body_html=render_markdown(row.body_md),
                attachments=files.get(row.id, []),
                target_names=sorted(names.get(user_id, "") for user_id in group),
                answer_ids=sorted((group | {row.author_id}) - {me}) if group else [],
            )
        )
    return views


async def write_reply(
    session: AsyncSession,
    post: Post,
    author: User,
    body: str,
    target_ids: set[int],
) -> tuple[Post, set[int]]:
    """회신을 남기고 알릴 사람을 돌려준다. 대상이 있으면 특정인 회신이다.

    대상은 메일의 참여자 중에서만 고른다. 참여자가 아닌 사람에게는 전달로 보낸다.
    """
    everyone = await mail_participants(session, post.id)
    targets = target_ids - {author.id}
    if not targets <= everyone:
        raise MailError("회신 대상은 이 메일의 참여자 중에서만 고를 수 있습니다.")
    if target_ids and not targets:
        raise MailError("회신 대상을 다시 골라 주세요.")
    reply = Post(
        channel_id=post.channel_id, parent_post_id=post.id, author_id=author.id, body_md=body
    )
    session.add(reply)
    await session.flush()
    session.add_all(MailReplyTarget(post_id=reply.id, user_id=user_id) for user_id in targets)
    # 내 회신은 내게 안 읽음이 아니다.
    await session.execute(
        update(MailBox)
        .where(MailBox.post_id == post.id, MailBox.user_id == author.id)
        .values(last_read_post_id=func.greatest(MailBox.last_read_post_id, reply.id))
    )
    await session.flush()
    return reply, (targets or everyone) - {author.id}


async def reply_people(
    session: AsyncSession, post_id: int, me: int, query: str = ""
) -> list[dict[str, object]]:
    """특정인 회신의 대상 후보. 이 메일의 참여자에서 나를 뺀 사람이다."""
    rows = await picker_rows(session, await mail_participants(session, post_id) - {me})
    query = query.strip().lower()
    keys = ("name", "email", "department")
    return [row for row in rows if not query or any(query in str(row[k]).lower() for k in keys)]


async def recall(session: AsyncSession, post: Post, me: int) -> set[int]:
    """보낸 지 1시간 이내이고 받는 사람·참조가 아무도 열지 않았을 때만 취소한다.

    받는 사람에게서는 사라지고 보낸 사람의 보낸 메일함에는 "발송 취소"로 남는다.
    돌려주는 값은 개수가 바뀌는 받는 사람·참조다.
    """
    if post.author_id != me:
        raise MailError("보낸 사람만 발송을 취소할 수 있습니다.")
    mail = await session.scalar(select(Mail).where(Mail.post_id == post.id).with_for_update())
    if mail is None or mail.sent_at is None or mail.recalled_at is not None:
        raise MailError("취소할 수 있는 메일이 아닙니다.")
    now = datetime.now(UTC)
    if now - mail.sent_at > RECALL_WINDOW:
        raise MailError("보낸 지 1시간이 지나 취소할 수 없습니다.")
    receivers = dict(
        (
            await session.execute(
                select(MailBox.user_id, MailBox.opened_at).where(
                    MailBox.post_id == post.id, MailBox.role != "from"
                )
            )
        ).all()
    )
    if any(opened is not None for opened in receivers.values()):
        raise MailError("이미 연 사람이 있어 취소할 수 없습니다.")
    mail.recalled_at = now
    await session.flush()
    return set(receivers)


async def source_mail(
    session: AsyncSession, authz, source_id: int, kind: str
) -> tuple[Post, list[Attachment]]:
    """전달할 메일이나 다시 쓸 발송 취소 메일과 그 첨부. 볼 수 없으면 MailError다."""
    post = await session.get(Post, source_id)
    mail = await session.get(Mail, source_id)
    if post is None or mail is None or post.parent_post_id is not None:
        raise MailError("원 메일을 찾을 수 없습니다.")
    role = await authz.mail_role(post.id)
    if kind == "forward" and role is None:
        raise MailError("원 메일을 찾을 수 없습니다.")
    if kind == "rewrite" and (role != "from" or mail.recalled_at is None):
        raise MailError("발송 취소한 내 메일만 다시 쓸 수 있습니다.")
    files = list(
        await session.scalars(
            select(Attachment)
            .where(Attachment.post_id == post.id, Attachment.deleted_at.is_(None))
            .order_by(Attachment.id)
        )
    )
    return post, files


async def forward_form(session: AsyncSession, post: Post) -> DraftForm:
    """원 메일의 머리글과 본문을 인용으로 채운다. 회신은 옮기지 않는다."""
    people = await participants(session, post.id)
    mail = await session.get(Mail, post.id)

    def names(role: str) -> str:
        return ", ".join(person.name for person in people if person.role == role)

    sent = mail.sent_at.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M") if mail else ""
    header = [
        "---------- 전달한 메일 ----------",
        f"보낸 사람: {names('from')}",
        f"보낸 시각: {sent}",
        f"받는 사람: {names('to')}",
    ]
    if names("cc"):
        header.append(f"참조: {names('cc')}")
    header.append(f"제목: {post.title}")
    quoted = "\n".join(f"> {line}" if line else ">" for line in post.body_md.splitlines())
    body = "\n\n" + "  \n".join(header) + ("\n\n" + quoted if quoted else "")
    return DraftForm(title=f"FW: {post.title}"[:200], body=body)


def can_recall(mail: Mail, people: list[Participant], now: datetime | None = None) -> bool:
    if mail.sent_at is None or mail.recalled_at is not None:
        return False
    if (now or datetime.now(UTC)) - mail.sent_at > RECALL_WINDOW:
        return False
    return all(person.opened_at is None for person in people if person.role != "from")
