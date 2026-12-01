"""시스템 건의(suggest_channel.md).

건의는 건의 채널의 최상위 글이다. 건의마다 suggestion에 처리 상태를,
suggestion_member에 참여자를 둔다.
권한은 permissions.py가 판정한다. 여기서는 건의를 만들고 목록과 쓰레드를 조회한다.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, delete, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.markdown import render_markdown
from app.models import (
    SUGGEST_RESULTS,
    SUGGEST_STATUSES,
    Attachment,
    Channel,
    Post,
    Suggestion,
    SuggestionMember,
    SuggestionRead,
    SuggestManager,
    User,
    WorkspaceGroup,
)
from app.services.admin import is_admin_email
from app.services.approvals import primary_departments, search_people

SUGGEST_NAME = "건의"
# 건의 그룹과 채널을 처음 만들 때 두 요청이 겹치지 않게 잡는 잠금 번호(메일은 7_330_001)
CREATE_LOCK = 7_330_002
PAGE_SIZE = 50
# 관리자 목록의 거르기. open은 완료가 아닌 건의다.
FILTERS = {"open": "처리 중", **SUGGEST_STATUSES, "all": "전체"}


class SuggestError(Exception):
    pass


async def find_suggest_channel(session: AsyncSession) -> Channel | None:
    return await session.scalar(select(Channel).where(Channel.type == "suggest").limit(1))


async def suggest_channel(session: AsyncSession, user_id: int) -> Channel:
    """건의 채널은 하나다. 없으면 처음 올리는 사람이 시스템 그룹과 함께 만든다."""
    channel = await find_suggest_channel(session)
    if channel is not None:
        return channel
    await session.execute(select(func.pg_advisory_xact_lock(CREATE_LOCK)))
    channel = await find_suggest_channel(session)
    if channel is not None:
        return channel
    group = WorkspaceGroup(name=SUGGEST_NAME, created_by=user_id, is_system=True)
    session.add(group)
    await session.flush()
    channel = Channel(group_id=group.id, type="suggest", name=SUGGEST_NAME, pin_limit=0)
    session.add(channel)
    await session.flush()
    return channel


async def write_suggestion(
    session: AsyncSession, channel: Channel, author: User, *, title: str, body: str
) -> Post:
    title = title.strip()
    if not title:
        raise SuggestError("제목을 입력해 주세요.")
    post = Post(channel_id=channel.id, author_id=author.id, title=title, body_md=body)
    session.add(post)
    await session.flush()
    session.add_all(
        [
            Suggestion(post_id=post.id, status="registered"),
            SuggestionMember(post_id=post.id, user_id=author.id, role="author"),
            SuggestionRead(post_id=post.id, user_id=author.id, last_read_post_id=post.id),
        ]
    )
    await session.flush()
    return post


# 목록 ------------------------------------------------------------------------------------------


def _alive_reply(reply):
    return and_(reply.parent_post_id == Post.id, reply.deleted_at.is_(None))


def _reply_columns(me: int):
    """(마지막 답글, 남이 쓴 마지막 답글, 답글 수)"""
    reply = aliased(Post)
    alive = _alive_reply(reply)
    latest = select(func.max(reply.id)).where(alive).correlate(Post).scalar_subquery()
    latest_other = (
        select(func.max(reply.id))
        .where(alive, reply.author_id != me)
        .correlate(Post)
        .scalar_subquery()
    )
    count = select(func.count(reply.id)).where(alive).correlate(Post).scalar_subquery()
    return latest, latest_other, count


def _latest_at():
    """마지막 활동 시각. 답글이 없으면 올린 시각이다."""
    reply = aliased(Post)
    latest = (
        select(func.max(reply.created_at))
        .where(_alive_reply(reply))
        .correlate(Post)
        .scalar_subquery()
    )
    return func.coalesce(latest, Post.created_at)


def _unread(me: int, latest_other):
    """남이 쓴 건의나 답글 중 읽은 위치보다 큰 번호가 있으면 안 읽음이다."""
    last_read = (
        select(SuggestionRead.last_read_post_id)
        .where(SuggestionRead.post_id == Post.id, SuggestionRead.user_id == me)
        .correlate(Post)
        .scalar_subquery()
    )
    read = func.coalesce(last_read, 0)
    return or_(and_(Post.author_id != me, Post.id > read), func.coalesce(latest_other, 0) > read)


def member_of(me: int, post_id=Post.id):
    return exists().where(SuggestionMember.post_id == post_id, SuggestionMember.user_id == me)


@dataclass
class SuggestRow:
    post: Post
    suggestion: Suggestion
    author_name: str
    reply_count: int
    unread: bool
    has_files: bool
    last_activity_id: int
    last_activity_at: datetime


async def list_suggestions(
    session: AsyncSession,
    me: int,
    *,
    manager: bool,
    status: str = "open",
    q: str = "",
    page: int = 1,
) -> tuple[list[SuggestRow], bool]:
    """관리자는 모든 건의를, 그 밖의 사람은 자기가 참여한 건의를 본다."""
    latest, latest_other, count = _reply_columns(me)
    unread = _unread(me, latest_other)
    has_files = exists().where(Attachment.post_id == Post.id, Attachment.deleted_at.is_(None))
    query = (
        select(Post, Suggestion, User.name, count, unread, has_files, latest, _latest_at())
        .join(Suggestion, Suggestion.post_id == Post.id)
        .join(User, User.id == Post.author_id)
        .where(Post.parent_post_id.is_(None), Post.deleted_at.is_(None))
    )
    if not manager:
        query = query.where(member_of(me))
    if status == "open":
        query = query.where(Suggestion.status != "done")
    elif status in SUGGEST_STATUSES:
        query = query.where(Suggestion.status == status)
    if q.strip():
        query = query.where(
            or_(
                Post.title.contains(q.strip(), autoescape=True),
                Post.body_md.contains(q.strip(), autoescape=True),
            )
        )
    page = max(page, 1)
    rows = (
        await session.execute(
            query.order_by(func.coalesce(latest, Post.id).desc(), Post.id.desc())
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1)
        )
    ).all()
    return [
        SuggestRow(
            post=post,
            suggestion=suggestion,
            author_name=name,
            reply_count=replies or 0,
            unread=bool(is_unread),
            has_files=bool(files),
            last_activity_id=last or post.id,
            last_activity_at=last_at,
        )
        for post, suggestion, name, replies, is_unread, files, last, last_at in rows[:PAGE_SIZE]
    ], len(rows) > PAGE_SIZE


# 건의 한 건 ------------------------------------------------------------------------------------


@dataclass
class Member:
    user_id: int
    name: str
    department: str
    role: str


async def members(session: AsyncSession, post_id: int) -> list[Member]:
    rows = list(
        await session.execute(
            select(SuggestionMember, User.name)
            .join(User, User.id == SuggestionMember.user_id)
            .where(SuggestionMember.post_id == post_id)
            .order_by(SuggestionMember.added_at, User.name)
        )
    )
    departments = await primary_departments(session, [row.user_id for row, _ in rows])
    people = [
        Member(row.user_id, name, departments.get(row.user_id, ""), row.role) for row, name in rows
    ]
    return sorted(people, key=lambda person: person.role != "author")


@dataclass
class ReplyView:
    post: Post
    author_name: str
    body_html: str
    attachments: list[Attachment]
    # 답글을 쓴 사람이 건의 관리자로 쓴 것인지. 참여자가 아닌 관리자의 답글을 구분해 보여 준다.
    by_manager: bool


async def reply_count(session: AsyncSession, post_id: int) -> int:
    return (
        await session.scalar(
            select(func.count()).where(Post.parent_post_id == post_id, Post.deleted_at.is_(None))
        )
    ) or 0


async def attachments(session: AsyncSession, post_id: int) -> list[Attachment]:
    return list(
        await session.scalars(
            select(Attachment)
            .where(Attachment.post_id == post_id, Attachment.deleted_at.is_(None))
            .order_by(Attachment.id)
        )
    )


async def replies(session: AsyncSession, post: Post, managers: set[int]) -> list[ReplyView]:
    rows = list(
        await session.scalars(
            select(Post)
            .where(Post.parent_post_id == post.id, Post.deleted_at.is_(None))
            .order_by(Post.id)
        )
    )
    if not rows:
        return []
    ids = [row.id for row in rows]
    names = dict(
        (
            await session.execute(
                select(User.id, User.name).where(User.id.in_({row.author_id for row in rows}))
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
    return [
        ReplyView(
            post=row,
            author_name=names.get(row.author_id, ""),
            body_html=render_markdown(row.body_md),
            attachments=files.get(row.id, []),
            by_manager=row.author_id in managers,
        )
        for row in rows
    ]


async def mark_read(session: AsyncSession, post: Post, me: int) -> bool:
    """건의와 마지막 답글까지 읽은 것으로 한다. 바뀌면 True."""
    latest = await session.scalar(
        select(func.max(Post.id)).where(Post.parent_post_id == post.id, Post.deleted_at.is_(None))
    )
    last = max(post.id, latest or 0)
    result = await session.execute(
        insert(SuggestionRead)
        .values(post_id=post.id, user_id=me, last_read_post_id=last)
        .on_conflict_do_update(
            index_elements=[SuggestionRead.post_id, SuggestionRead.user_id],
            set_={"last_read_post_id": last},
            where=SuggestionRead.last_read_post_id < last,
        )
    )
    return result.rowcount > 0


async def write_reply(session: AsyncSession, post: Post, author: User, body: str) -> Post:
    reply = Post(
        channel_id=post.channel_id, parent_post_id=post.id, author_id=author.id, body_md=body
    )
    session.add(reply)
    await session.flush()
    # 내 답글은 내게 안 읽음이 아니다.
    await mark_read(session, post, author.id)
    return reply


# 건의 관리자 -----------------------------------------------------------------------------------


@dataclass
class Manager:
    user_id: int
    name: str
    email: str
    department: str


async def designated_managers(session: AsyncSession) -> list[Manager]:
    rows = list(
        await session.execute(
            select(User)
            .join(SuggestManager, SuggestManager.user_id == User.id)
            .order_by(User.name, User.id)
        )
    )
    departments = await primary_departments(session, [user.id for (user,) in rows])
    return [
        Manager(user.id, user.name, user.email, departments.get(user.id, "")) for (user,) in rows
    ]


async def add_managers(session: AsyncSession, user_ids: Iterable[int], actor_id: int) -> set[int]:
    """활성 사용자만 지정한다. 새로 넣은 사람을 돌려준다.

    시스템 관리자는 이미 관리자라 넣지 않는다.
    """
    wanted = set(user_ids)
    users = list(
        await session.scalars(select(User).where(User.id.in_(wanted), User.status == "active"))
    )
    if len(users) != len(wanted):
        raise SuggestError("지정할 수 없는 사람이 있습니다. 다시 골라 주세요.")
    candidates = [user for user in users if not is_admin_email(user.email)]
    if not candidates:
        return set()
    added = await session.scalars(
        insert(SuggestManager)
        .values([{"user_id": user.id, "added_by": actor_id} for user in candidates])
        .on_conflict_do_nothing()
        .returning(SuggestManager.user_id)
    )
    return set(added)


async def remove_manager(session: AsyncSession, user_id: int) -> bool:
    result = await session.execute(delete(SuggestManager).where(SuggestManager.user_id == user_id))
    return result.rowcount > 0


# 처리 상태(2단계) ------------------------------------------------------------------------------

# 다음 단계와 한 단계 전. 완료의 전 단계는 완료 직전 상태(done_from)다.
NEXT = {"registered": "accepted", "accepted": "confirmed"}
PREVIOUS = {"accepted": "registered", "confirmed": "accepted"}
NOTE_LENGTH = 500
# 접수 전에 바로 완료할 수 있는 결과(suggest_channel.md 2절 #6)
REGISTERED_RESULTS = ("duplicate", "other")


@dataclass
class StatusChange:
    before: str
    after: str
    result: str | None = None
    note: str | None = None
    # 완료하면 쓰레드에 남긴 답글
    line: Post | None = None


async def lock_suggestion(session: AsyncSession, post_id: int, expected: str) -> Suggestion:
    """상태 행을 잡고, 화면을 연 뒤 다른 관리자가 먼저 바꿨으면 막는다."""
    row = await session.get(Suggestion, post_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise SuggestError("건의를 찾을 수 없습니다.")
    if row.status != expected:
        raise SuggestError("다른 관리자가 먼저 상태를 바꿨습니다. 화면을 새로 고쳐 주세요.")
    return row


def result_line(result: str, note: str | None) -> str:
    text = f"**완료** · {SUGGEST_RESULTS[result]}"
    return f"{text}\n\n{note}" if note else text


async def change_status(
    session: AsyncSession,
    post: Post,
    actor: User,
    *,
    action: str,
    expected: str,
    result: str = "",
    note: str = "",
) -> StatusChange:
    """advance는 다음 단계, complete는 완료, revert는 한 단계 전이다.

    관리자 판정은 부르는 쪽이 한다.
    """
    row = await lock_suggestion(session, post.id, expected)
    before = row.status
    note = note.strip()
    change = StatusChange(before=before, after=before)
    if action == "advance":
        if before not in NEXT:
            raise SuggestError("다음 단계가 없습니다. 완료는 결과를 골라 처리해 주세요.")
        change.after = NEXT[before]
    elif action == "complete":
        if before == "done":
            raise SuggestError("이미 완료된 건의입니다.")
        if result not in SUGGEST_RESULTS:
            raise SuggestError("완료 결과를 골라 주세요.")
        if before == "registered" and result not in REGISTERED_RESULTS:
            raise SuggestError("접수 전에는 '중복' 또는 '기타'로만 완료할 수 있습니다.")
        if result == "other" and not note:
            raise SuggestError("'기타'는 내용을 적어 주세요.")
        if len(note) > NOTE_LENGTH:
            raise SuggestError(f"내용은 {NOTE_LENGTH}자까지 적을 수 있습니다.")
        change.after, change.result, change.note = "done", result, note or None
        row.result, row.result_note, row.done_from = result, note or None, before
    elif action == "revert":
        if before == "done":
            change.after = row.done_from or "accepted"
            row.result = row.result_note = row.done_from = None
        elif before in PREVIOUS:
            change.after = PREVIOUS[before]
        else:
            raise SuggestError("되돌릴 단계가 없습니다.")
    else:
        raise SuggestError("알 수 없는 처리입니다.")
    row.status = change.after
    row.status_changed_at = func.now()
    row.status_changed_by = actor.id
    if action == "complete":
        change.line = await write_reply(session, post, actor, result_line(result, change.note))
    await session.flush()
    return change


def can_edit(row: Suggestion) -> bool:
    """등록자는 확정 전까지 고친다."""
    return row.status in ("registered", "accepted")


def can_delete(row: Suggestion) -> bool:
    """등록자는 접수 전까지 지운다."""
    return row.status == "registered"


# 참여자(2단계) ---------------------------------------------------------------------------------


async def add_members(
    session: AsyncSession, post: Post, user_ids: Iterable[int], actor_id: int
) -> set[int]:
    """활성 사용자만 넣는다. 이미 참여자인 사람은 건너뛴다. 새로 넣은 사람을 돌려준다."""
    wanted = set(user_ids)
    if not wanted:
        raise SuggestError("추가할 사람을 골라 주세요.")
    found = set(
        await session.scalars(select(User.id).where(User.id.in_(wanted), User.status == "active"))
    )
    if found != wanted:
        raise SuggestError("추가할 수 없는 사람이 있습니다. 다시 골라 주세요.")
    added = await session.scalars(
        insert(SuggestionMember)
        .values(
            [
                {"post_id": post.id, "user_id": user_id, "role": "added", "added_by": actor_id}
                for user_id in sorted(wanted)
            ]
        )
        .on_conflict_do_nothing()
        .returning(SuggestionMember.user_id)
    )
    return set(added)


async def remove_member(session: AsyncSession, post: Post, user_id: int) -> bool:
    """추가된 사람만 뺀다. 등록자는 뺄 수 없다."""
    role = await session.scalar(
        select(SuggestionMember.role).where(
            SuggestionMember.post_id == post.id, SuggestionMember.user_id == user_id
        )
    )
    if role is None:
        return False
    if role == "author":
        raise SuggestError("등록자는 뺄 수 없습니다.")
    await session.execute(
        delete(SuggestionMember).where(
            SuggestionMember.post_id == post.id, SuggestionMember.user_id == user_id
        )
    )
    return True


async def member_candidates(
    session: AsyncSession, post_id: int, query: str
) -> list[dict[str, object]]:
    """인원 추가 후보. 이미 참여자인 사람은 뺀다."""
    current = await session.scalars(
        select(SuggestionMember.user_id).where(SuggestionMember.post_id == post_id)
    )
    return await search_people(session, query, set(current))


# 개수와 실시간(3단계) --------------------------------------------------------------------------


def visible_roots(me: int, manager: bool):
    """내가 볼 수 있는 건의(지우지 않은 최상위 글) 조건."""
    alive = and_(
        Post.parent_post_id.is_(None),
        Post.deleted_at.is_(None),
        exists().where(Suggestion.post_id == Post.id),
    )
    return alive if manager else and_(alive, member_of(me))


async def unread_count(session: AsyncSession, me: int, manager: bool) -> int:
    """안 읽은 건의 수. 관리자는 아직 열지 않은 새 건의도 센다."""
    _, latest_other, _ = _reply_columns(me)
    return (
        await session.scalar(
            select(func.count())
            .select_from(Post)
            .where(visible_roots(me, manager), _unread(me, latest_other))
        )
    ) or 0


async def activity_marker(session: AsyncSession, me: int, manager: bool) -> str:
    """볼 수 있는 건의의 변화 표시. 바뀌면 열린 건의 화면과 목록을 새로 그린다.

    새 글·답글은 가장 큰 글 번호로, 상태 변경·고치기·지우기·인원 변경은 시각과 개수로 잡는다.
    값만 보내므로 내용은 드러나지 않는다.
    """
    reply = aliased(Post)
    roots = select(Post.id).where(visible_roots(me, manager)).subquery()
    newest = await session.scalar(
        select(func.max(reply.id)).where(
            or_(reply.id.in_(select(roots.c.id)), reply.parent_post_id.in_(select(roots.c.id)))
        )
    )
    row = (
        await session.execute(
            select(
                func.count(roots.c.id),
                func.max(Suggestion.status_changed_at),
                func.max(func.greatest(Post.edited_at, Post.deleted_at)),
            )
            .select_from(roots)
            .join(Suggestion, Suggestion.post_id == roots.c.id)
            .join(Post, or_(Post.id == roots.c.id, Post.parent_post_id == roots.c.id))
        )
    ).one()
    members = await session.scalar(
        select(func.count())
        .select_from(SuggestionMember)
        .where(SuggestionMember.post_id.in_(select(roots.c.id)))
    )
    stamps = [value.timestamp() if value else 0 for value in row[1:]]
    return f"{newest or 0}:{row[0]}:{members or 0}:{stamps[0]:.3f}:{stamps[1]:.3f}"


def search_condition(me: int, manager: bool, parent):
    """통합 검색에 넣을 건의 조건. 지운 건의의 답글은 나오지 않는다."""
    root_ok = visible_roots(me, manager)
    parent_alive = and_(
        parent.deleted_at.is_(None),
        exists().where(Suggestion.post_id == parent.id),
    )
    reply_ok = parent_alive if manager else and_(parent_alive, member_of(me, parent.id))
    return or_(
        and_(Post.parent_post_id.is_(None), root_ok),
        and_(Post.parent_post_id.is_not(None), reply_ok),
    )
