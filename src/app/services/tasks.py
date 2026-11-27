"""할 일·일정 채널의 할 일. 책임자 1명과 담당자 1명 이상, 기한, 상태를 다룬다.

완료는 책임자만 한다. 담당자는 시작하고, 마치면 완료 요청을 한다(task_channel.md 6절).
제목과 본문은 글(post)에 두므로 검색과 쓰레드는 다른 채널과 같다.
"""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time

from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.templating import LOCAL_TZ
from app.models import Channel, Post, PostRevision, Task, TaskAssignee, TaskChange, User
from app.services.audit import record_audit
from app.services.permissions import ChannelAccess, access_for_users

MAX_TITLE = 200
MAX_ASSIGNEES = 20
MAX_NOTE = 1000
PAGE_SIZE = 50

STATUS_LABELS = {
    "todo": "할 일",
    "doing": "진행 중",
    "review": "완료 요청",
    "done": "완료",
    "canceled": "취소",
}
OPEN_STATUSES = ("todo", "doing", "review")
WEEKDAYS = "월화수목금토일"


class TaskError(Exception):
    """stale이면 다른 사람이 먼저 바꿨다는 뜻이다. 화면을 새로 열어야 한다."""

    def __init__(self, message: str, *, stale: bool = False, forbidden: bool = False) -> None:
        super().__init__(message)
        self.stale = stale
        self.forbidden = forbidden


@dataclass(frozen=True)
class Action:
    label: str
    sources: tuple[str, ...]
    target: str
    # owner: 책임자, assignee: 책임자를 겸하지 않는 담당자, worker: 담당자와 책임자,
    # keeper: 책임자와 그룹 관리자
    who: str
    needs_note: bool = False
    takes_note: bool = False


ACTIONS = {
    "start": Action("시작", ("todo",), "doing", "worker"),
    "request": Action("완료 요청", ("todo", "doing"), "review", "assignee", takes_note=True),
    "complete": Action("완료", ("todo", "doing", "review"), "done", "owner"),
    "return": Action("되돌리기", ("review",), "doing", "owner", needs_note=True, takes_note=True),
    "reopen": Action("다시 열기", ("done",), "doing", "owner"),
    "cancel": Action("취소", OPEN_STATUSES, "canceled", "keeper"),
    "restore": Action("되살리기", ("canceled",), "todo", "keeper"),
}


@dataclass
class TaskDoc:
    post: Post
    channel: Channel
    task: Task
    assignees: list[int] = field(default_factory=list)

    def is_owner(self, user_id: int) -> bool:
        return self.task.owner_id == user_id

    def is_assignee(self, user_id: int) -> bool:
        return user_id in self.assignees

    @property
    def people(self) -> set[int]:
        return {self.task.owner_id, *self.assignees}


def now() -> datetime:
    return datetime.now(UTC)


def today() -> date:
    return now().astimezone(LOCAL_TZ).date()


async def assignee_ids(session: AsyncSession, post_id: int) -> list[int]:
    return list(
        await session.scalars(
            select(TaskAssignee.user_id)
            .where(TaskAssignee.post_id == post_id)
            .order_by(TaskAssignee.added_at, TaskAssignee.user_id)
        )
    )


async def load_doc(
    session: AsyncSession, post: Post, channel: Channel, *, lock: bool = False
) -> TaskDoc | None:
    task = await session.get(Task, post.id, with_for_update=lock or None)
    if task is None:
        return None
    return TaskDoc(post, channel, task, await assignee_ids(session, post.id))


async def eligible(session: AsyncSession, channel: Channel, user_ids: Iterable[int]) -> set[int]:
    """책임자와 담당자가 될 수 있는 사람: 활성이고 채널을 읽을 수 있다."""
    ids = set(user_ids)
    if not ids:
        return set()
    active = set(
        await session.scalars(select(User.id).where(User.id.in_(ids), User.status == "active"))
    )
    access = await access_for_users(session, channel, active)
    return {user_id for user_id in active if access[user_id].read}


async def channel_readers(session: AsyncSession, channel: Channel) -> set[int]:
    users = await session.scalars(select(User.id).where(User.status == "active"))
    return await eligible(session, channel, users)


async def names(session: AsyncSession, user_ids: Iterable[int]) -> dict[int, str]:
    ids = set(user_ids)
    if not ids:
        return {}
    return dict((await session.execute(select(User.id, User.name).where(User.id.in_(ids)))).all())


def clean_title(title: str) -> str:
    title = " ".join(title.split())
    if not title or len(title) > MAX_TITLE:
        raise TaskError(f"제목을 {MAX_TITLE}자까지 입력해 주세요.")
    return title


def parse_due(due_date: str, due_time: str) -> tuple[date | None, time | None]:
    due_date, due_time = due_date.strip(), due_time.strip()
    if not due_date:
        if due_time:
            raise TaskError("기한 시각은 날짜와 함께 입력해 주세요.")
        return None, None
    try:
        day = date.fromisoformat(due_date)
        hour = time.fromisoformat(due_time) if due_time else None
    except ValueError as error:
        raise TaskError("기한 형식이 맞지 않습니다.") from error
    if not date(2000, 1, 1) <= day <= date(2100, 12, 31):
        raise TaskError("기한 날짜가 맞지 않습니다.")
    return day, hour.replace(second=0, microsecond=0) if hour else None


def due_text(day: date | None, hour: time | None) -> str:
    if day is None:
        return "없음"
    text = f"{day:%m-%d}({WEEKDAYS[day.weekday()]})"
    return f"{text} {hour:%H:%M}" if hour else text


def is_overdue(task: Task, at: datetime | None = None) -> bool:
    if task.due_date is None or task.status in ("done", "canceled"):
        return False
    local = (at or now()).astimezone(LOCAL_TZ)
    if task.due_time is None:
        return local.date() > task.due_date
    return local.replace(tzinfo=None) > datetime.combine(task.due_date, task.due_time)


async def check_people(
    session: AsyncSession, channel: Channel, owner_id: int, assignees: Sequence[int]
) -> list[int]:
    """담당자는 고른 순서를 지키고 겹친 사람은 한 번만 넣는다."""
    picked = list(dict.fromkeys(assignees))
    if not picked:
        raise TaskError("담당자를 한 명 이상 지정해 주세요.")
    if len(picked) > MAX_ASSIGNEES:
        raise TaskError(f"담당자는 {MAX_ASSIGNEES}명까지입니다.")
    allowed = await eligible(session, channel, {owner_id, *picked})
    if owner_id not in allowed:
        raise TaskError("책임자는 이 채널을 읽을 수 있는 사람이어야 합니다.")
    if missing := [user_id for user_id in picked if user_id not in allowed]:
        found = await names(session, missing)
        raise TaskError(
            "담당자는 이 채널을 읽을 수 있는 사람이어야 합니다: "
            + ", ".join(found.get(user_id, str(user_id)) for user_id in missing)
        )
    return picked


def add_change(
    session: AsyncSession,
    doc: TaskDoc,
    actor_id: int,
    kind: str,
    before: str | None,
    after: str | None,
    note: str | None = None,
) -> None:
    session.add(
        TaskChange(
            post_id=doc.post.id,
            actor_id=actor_id,
            field=kind,
            before=before,
            after=after,
            note=note or None,
            created_at=now(),
        )
    )


async def people_text(session: AsyncSession, user_ids: Sequence[int]) -> str:
    found = await names(session, user_ids)
    return ", ".join(found.get(user_id, "") for user_id in user_ids)


async def create_task(
    session: AsyncSession,
    channel: Channel,
    author: User,
    *,
    title: str,
    body: str,
    owner_id: int,
    assignees: Sequence[int],
    due_date: str = "",
    due_time: str = "",
) -> TaskDoc:
    title = clean_title(title)
    day, hour = parse_due(due_date, due_time)
    picked = await check_people(session, channel, owner_id, assignees)
    post = Post(channel_id=channel.id, author_id=author.id, body_md=body, title=title)
    session.add(post)
    await session.flush()
    task = Task(
        post_id=post.id, depth=1, owner_id=owner_id, status="todo", due_date=day, due_time=hour
    )
    session.add(task)
    await session.flush()
    session.add_all(
        TaskAssignee(post_id=post.id, user_id=user_id, added_by=author.id) for user_id in picked
    )
    record_audit(
        session,
        actor_id=author.id,
        action="task.create",
        target_type="post",
        target_id=post.id,
        owner_id=owner_id,
        assignee_ids=picked,
        due=day.isoformat() if day else None,
    )
    return TaskDoc(post, channel, task, picked)


def may(doc: TaskDoc, action: Action, user_id: int, is_manager: bool) -> bool:
    owner = doc.is_owner(user_id)
    if action.who == "owner":
        return owner
    if action.who == "assignee":
        return doc.is_assignee(user_id) and not owner
    if action.who == "worker":
        return owner or doc.is_assignee(user_id)
    return owner or is_manager


def available_actions(doc: TaskDoc, user_id: int, is_manager: bool) -> list[tuple[str, Action]]:
    return [
        (key, action)
        for key, action in ACTIONS.items()
        if doc.task.status in action.sources and may(doc, action, user_id, is_manager)
    ]


def change_status(
    session: AsyncSession,
    doc: TaskDoc,
    actor: User,
    key: str,
    expected: str,
    note: str = "",
    *,
    is_manager: bool = False,
) -> None:
    action = ACTIONS.get(key)
    if action is None:
        raise TaskError("할 수 없는 동작입니다.")
    if not may(doc, action, actor.id, is_manager):
        raise TaskError(f"{action.label}은(는) 할 수 없습니다.", forbidden=True)
    task = doc.task
    if task.status != expected or task.status not in action.sources:
        raise TaskError("다른 사람이 먼저 상태를 바꿨습니다. 새로고침해 주세요.", stale=True)
    note = note.strip()
    if len(note) > MAX_NOTE:
        raise TaskError(f"의견은 {MAX_NOTE}자까지입니다.")
    if action.needs_note and not note:
        raise TaskError("사유를 입력해 주세요.")
    before = task.status
    stamp = now()
    task.status = action.target
    if key == "request":
        task.requested_at, task.requested_by = stamp, actor.id
    elif key == "complete":
        task.completed_at, task.completed_by = stamp, actor.id
    elif key in ("return", "reopen", "restore"):
        task.requested_at = task.requested_by = None
        task.completed_at = task.completed_by = None
    add_change(
        session,
        doc,
        actor.id,
        "status",
        STATUS_LABELS[before],
        STATUS_LABELS[task.status],
        note if action.takes_note else None,
    )
    record_audit(
        session,
        actor_id=actor.id,
        action=f"task.{key}",
        target_type="post",
        target_id=doc.post.id,
        before=before,
        after=task.status,
        **({"note": note} if note and action.takes_note else {}),
    )


async def change_assignees(
    session: AsyncSession, doc: TaskDoc, actor: User, user_ids: Sequence[int]
) -> set[int]:
    """책임자만 바꾼다. 바뀐 사람(들어오고 나간 사람)을 돌려준다."""
    if not doc.is_owner(actor.id):
        raise TaskError("담당자는 책임자만 바꿀 수 있습니다.", forbidden=True)
    if doc.task.status in ("done", "canceled"):
        raise TaskError("끝난 할 일의 담당자는 바꿀 수 없습니다.", stale=True)
    picked = list(dict.fromkeys(user_ids))
    if not picked:
        raise TaskError("마지막 담당자는 뺄 수 없습니다. 다른 사람으로 바꿔 주세요.")
    before = doc.assignees
    if set(picked) == set(before):
        return set()
    kept = set(before) & set(picked)
    new = [user_id for user_id in picked if user_id not in kept]
    await check_people(session, doc.channel, doc.task.owner_id, new or picked)
    if len(picked) > MAX_ASSIGNEES:
        raise TaskError(f"담당자는 {MAX_ASSIGNEES}명까지입니다.")
    rows = await session.scalars(select(TaskAssignee).where(TaskAssignee.post_id == doc.post.id))
    for row in rows:
        if row.user_id not in kept:
            await session.delete(row)
    session.add_all(
        TaskAssignee(post_id=doc.post.id, user_id=user_id, added_by=actor.id) for user_id in new
    )
    after = [*[user_id for user_id in before if user_id in kept], *new]
    add_change(
        session,
        doc,
        actor.id,
        "assignees",
        await people_text(session, before),
        await people_text(session, after),
    )
    record_audit(
        session,
        actor_id=actor.id,
        action="task.assignees",
        target_type="post",
        target_id=doc.post.id,
        before=before,
        after=after,
    )
    doc.assignees = after
    return set(before) ^ set(after)


async def change_owner(
    session: AsyncSession, doc: TaskDoc, actor: User, owner_id: int, *, is_manager: bool
) -> set[int]:
    """현재 책임자가 넘기거나 그룹 관리자가 바꾼다. 상위 책임자는 하위 할 일 단계에서 더한다."""
    if not (doc.is_owner(actor.id) or is_manager):
        raise TaskError("책임자는 현재 책임자나 그룹 관리자가 바꿀 수 있습니다.", forbidden=True)
    if doc.task.status in ("done", "canceled"):
        raise TaskError("끝난 할 일의 책임자는 바꿀 수 없습니다.", stale=True)
    before = doc.task.owner_id
    if owner_id == before:
        return set()
    if owner_id not in await eligible(session, doc.channel, {owner_id}):
        raise TaskError("책임자는 이 채널을 읽을 수 있는 사람이어야 합니다.")
    found = await names(session, {before, owner_id})
    doc.task.owner_id = owner_id
    add_change(session, doc, actor.id, "owner", found.get(before), found.get(owner_id))
    record_audit(
        session,
        actor_id=actor.id,
        action="task.owner",
        target_type="post",
        target_id=doc.post.id,
        before=before,
        after=owner_id,
        by_manager=is_manager and before != actor.id,
    )
    return {before, owner_id}


async def edit_task(
    session: AsyncSession,
    doc: TaskDoc,
    actor: User,
    *,
    title: str,
    body: str,
    due_date: str,
    due_time: str,
) -> bool:
    """제목·본문은 작성자와 책임자가, 기한은 책임자가 고친다. 본문이 바뀌면 True."""
    owner = doc.is_owner(actor.id)
    if not (owner or doc.post.author_id == actor.id):
        raise TaskError("작성자와 책임자만 고칠 수 있습니다.", forbidden=True)
    if doc.task.status == "canceled":
        raise TaskError("취소한 할 일은 고칠 수 없습니다. 되살린 뒤에 고쳐 주세요.", stale=True)
    title = clean_title(title)
    day, hour = parse_due(due_date, due_time)
    post, task = doc.post, doc.task
    if (day, hour) != (task.due_date, task.due_time):
        if not owner:
            raise TaskError("기한은 책임자만 바꿀 수 있습니다.", forbidden=True)
        add_change(
            session,
            doc,
            actor.id,
            "due",
            due_text(task.due_date, task.due_time),
            due_text(day, hour),
        )
        record_audit(
            session,
            actor_id=actor.id,
            action="task.due",
            target_type="post",
            target_id=post.id,
            before=[str(task.due_date or ""), str(task.due_time or "")],
            after=[str(day or ""), str(hour or "")],
        )
        task.due_date, task.due_time = day, hour
    if title == post.title and body == post.body_md:
        return False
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
            edited_by=actor.id,
        )
    )
    if title != post.title:
        add_change(session, doc, actor.id, "title", post.title, title)
    post.title, post.body_md, post.edited_at = title, body, now()
    return True


# 쓰레드의 변경 기록


@dataclass(frozen=True)
class ChangeLine:
    created_at: datetime
    text: str
    note: str | None


def change_sentence(change: TaskChange, actor: str) -> str:
    if change.field == "status":
        return f"{actor}님이 상태를 {change.before}에서 {change.after}(으)로 바꿨습니다"
    # 받침에 맞춘 조사를 붙여 둔다.
    label = {"assignees": "담당자를", "owner": "책임자를", "due": "기한을", "title": "제목을"}.get(
        change.field, change.field
    )
    before, after = change.before or "없음", change.after or "없음"
    return f"{actor}님이 {label} {before}에서 {after}(으)로 바꿨습니다"


async def change_lines(session: AsyncSession, post_id: int) -> list[ChangeLine]:
    rows = await session.execute(
        select(TaskChange, User.name)
        .join(User, User.id == TaskChange.actor_id)
        .where(TaskChange.post_id == post_id)
        .order_by(TaskChange.id)
    )
    return [
        ChangeLine(change.created_at, change_sentence(change, name), change.note)
        for change, name in rows
    ]


# 목록


@dataclass
class TaskRow:
    post_id: int
    title: str
    status: str
    owner_name: str
    assignee_names: list[str]
    due: str
    overdue: bool
    reply_count: int
    mine: bool

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]

    @property
    def assignee_text(self) -> str:
        if len(self.assignee_names) <= 2:
            return ", ".join(self.assignee_names)
        return f"{self.assignee_names[0]} 외 {len(self.assignee_names) - 1}"


TABS = {
    "open": "진행 중인 일",
    "mine": "내가 담당",
    "owned": "내가 책임",
    "review": "완료 요청",
    "done": "완료",
    "canceled": "취소",
    "all": "전체",
}


@dataclass
class TaskListing:
    tab: str
    tabs: list[tuple[str, str, int]]
    rows: list[TaskRow]
    page: int
    pages: int


def tab_condition(tab: str, user_id: int):
    mine = select(TaskAssignee.post_id).where(TaskAssignee.user_id == user_id)
    return {
        "open": Task.status.in_(OPEN_STATUSES),
        "mine": and_(Task.status.in_(OPEN_STATUSES), Task.post_id.in_(mine)),
        "owned": and_(Task.status.in_(OPEN_STATUSES), Task.owner_id == user_id),
        "review": Task.status == "review",
        "done": Task.status == "done",
        "canceled": Task.status == "canceled",
        "all": True,
    }[tab]


def visible_tasks(channel: Channel, access: ChannelAccess, user_id: int):
    """쓰기만 있는 사람은 자기가 올린 할 일만 본다."""
    query = (
        select(Task, Post)
        .join(Post, Post.id == Task.post_id)
        .where(Post.channel_id == channel.id, Post.deleted_at.is_(None), Task.parent_id.is_(None))
    )
    if not access.read:
        query = query.where(Post.author_id == user_id)
    return query


async def build_rows(
    session: AsyncSession, pairs: Sequence[tuple[Task, Post]], user_id: int
) -> list[TaskRow]:
    ids = [task.post_id for task, _ in pairs]
    people: dict[int, list[int]] = defaultdict(list)
    for post_id, assignee in await session.execute(
        select(TaskAssignee.post_id, TaskAssignee.user_id)
        .where(TaskAssignee.post_id.in_(ids))
        .order_by(TaskAssignee.added_at, TaskAssignee.user_id)
    ):
        people[post_id].append(assignee)
    found = await names(
        session, {task.owner_id for task, _ in pairs} | {u for row in people.values() for u in row}
    )
    replies = dict(
        (
            await session.execute(
                select(Post.parent_post_id, func.count())
                .where(Post.parent_post_id.in_(ids), Post.deleted_at.is_(None))
                .group_by(Post.parent_post_id)
            )
        ).all()
    )
    at = now()
    return [
        TaskRow(
            post_id=task.post_id,
            title=post.title or "",
            status=task.status,
            owner_name=found.get(task.owner_id, ""),
            assignee_names=[found.get(one, "") for one in people[task.post_id]],
            due=due_text(task.due_date, task.due_time) if task.due_date else "",
            overdue=is_overdue(task, at),
            reply_count=replies.get(task.post_id, 0),
            mine=user_id == task.owner_id or user_id in people[task.post_id],
        )
        for task, post in pairs
    ]


async def task_list(
    session: AsyncSession,
    channel: Channel,
    access: ChannelAccess,
    user_id: int,
    tab: str = "open",
    page: int = 1,
) -> TaskListing:
    tab = tab if tab in TABS else "open"
    base = visible_tasks(channel, access, user_id).subquery()
    counts = {}
    for key in TABS:
        counts[key] = await session.scalar(
            select(func.count())
            .select_from(Task)
            .join(Post, Post.id == Task.post_id)
            .where(Task.post_id.in_(select(base.c.post_id)), tab_condition(key, user_id))
        )
    total = counts[tab] or 0
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 1), pages)
    # 기한 순. 기한 없는 할 일은 아래, 같은 기한이면 먼저 올린 순.
    pairs = (
        await session.execute(
            visible_tasks(channel, access, user_id)
            .where(tab_condition(tab, user_id))
            .order_by(
                case((Task.due_date.is_(None), 1), else_=0),
                Task.due_date,
                Task.due_time.nulls_last(),
                Task.post_id,
            )
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
    ).all()
    return TaskListing(
        tab=tab,
        tabs=[(key, label, counts[key] or 0) for key, label in TABS.items()],
        rows=await build_rows(session, pairs, user_id),
        page=page,
        pages=pages,
    )


async def task_row(session: AsyncSession, post: Post, user_id: int) -> TaskRow | None:
    task = await session.get(Task, post.id)
    if task is None or task.parent_id is not None:
        return None
    (row,) = await build_rows(session, [(task, post)], user_id)
    return row
