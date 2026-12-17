"""할 일 채널의 할 일. 책임자 1명과 담당자 1명 이상, 기한, 상태를 다룬다.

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
from app.models import (
    Channel,
    Department,
    Post,
    PostRevision,
    Task,
    TaskAssignee,
    TaskChange,
    User,
)
from app.services import notify
from app.services.audit import record_audit
from app.services.permissions import ChannelAccess, access_for_users
from app.services.thread_reads import new_reply_counts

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


MAX_DEPTH = 3
MAX_CHILDREN = 50


@dataclass
class TaskDoc:
    post: Post
    channel: Channel
    task: Task
    assignees: list[int] = field(default_factory=list)
    # 최상위부터 바로 위까지. 최상위 할 일은 비어 있다.
    ancestors: list[Task] = field(default_factory=list)

    def is_owner(self, user_id: int) -> bool:
        return self.task.owner_id == user_id

    def is_assignee(self, user_id: int) -> bool:
        return user_id in self.assignees

    def is_upper_owner(self, user_id: int) -> bool:
        """위 단계 어느 할 일의 책임자. 아래 하위의 책임자를 바꾸고 취소할 수 있다."""
        return any(row.owner_id == user_id for row in self.ancestors)

    @property
    def parent(self) -> Task | None:
        return self.ancestors[-1] if self.ancestors else None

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


async def chain_ids(session: AsyncSession, post_id: int) -> list[int] | None:
    """최상위부터 이 할 일까지의 번호. 할 일이 아니면 None."""
    task = await session.get(Task, post_id)
    if task is None:
        return None
    ids = [task.post_id]
    while task.parent_id is not None and len(ids) < MAX_DEPTH:
        task = await session.get(Task, task.parent_id)
        ids.append(task.post_id)
    return ids[::-1]


async def lock_tasks(session: AsyncSession, ids: Sequence[int]) -> dict[int, Task]:
    """할 일 행은 언제나 위 단계부터 잠근다. 상위 취소와 하위 다시 열기가 엇갈려도 막히지 않는다."""
    rows = await session.scalars(
        select(Task)
        .where(Task.post_id.in_(ids))
        .order_by(Task.depth, Task.post_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return {row.post_id: row for row in rows}


async def load_doc(
    session: AsyncSession, post: Post, channel: Channel, *, lock: bool = False
) -> TaskDoc | None:
    ids = await chain_ids(session, post.id)
    if ids is None:
        return None
    if lock:
        tasks = await lock_tasks(session, ids)
    else:
        tasks = {
            row.post_id: row
            for row in await session.scalars(select(Task).where(Task.post_id.in_(ids)))
        }
    task = tasks[post.id]
    ancestors = [tasks[one] for one in ids[:-1]]
    return TaskDoc(post, channel, task, await assignee_ids(session, post.id), ancestors)


async def children(session: AsyncSession, post_id: int) -> list[Task]:
    """지우지 않은 바로 아래 하위 할 일."""
    return list(
        await session.scalars(
            select(Task)
            .join(Post, Post.id == Task.post_id)
            .where(Task.parent_id == post_id, Post.deleted_at.is_(None))
            .order_by(Task.post_id)
        )
    )


async def descendant_ids(session: AsyncSession, post_id: int) -> list[int]:
    """지우지 않은 아래 모든 단계의 하위. 위 단계부터."""
    found: list[int] = []
    level = [post_id]
    while level:
        level = [row.post_id for parent in level for row in await children(session, parent)]
        found += level
    return found


async def open_children(session: AsyncSession, post_id: int) -> int:
    return sum(row.status in OPEN_STATUSES for row in await children(session, post_id))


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


async def expand_people(
    session: AsyncSession, channel: Channel | None, picks: Sequence[str | int]
) -> list[int]:
    """사람 번호와 @소속("d번호")을 사람 번호로 펼친다. 멘션과 같이 하위 소속까지 펼치고,
    소속으로 펼친 사람 중 이 채널을 읽을 수 없는 사람은 뺀다. 직접 고른 사람은 그대로 둔다.
    채널이 없으면(개인 일정) 활성 사용자를 모두 넣는다."""
    # mentions는 post_views를 거쳐 이 모듈과 이어진다. 여기서 부른다.
    from app.services.mentions import _department_members

    people: list[int] = []
    departments: list[int] = []
    for pick in picks:
        text = str(pick).strip()
        if text.startswith("d") and text[1:].isdigit():
            departments.append(int(text[1:]))
            people.append(-int(text[1:]))
        elif text.isdigit():
            people.append(int(text))
        else:
            raise TaskError("사람을 다시 골라 주세요.")
    if not departments:
        return list(dict.fromkeys(people))
    members = await _department_members(session, set(departments))
    everyone = {one for found in members.values() for one in found}
    if channel is None:
        allowed = set(
            await session.scalars(
                select(User.id).where(User.id.in_(everyone), User.status == "active")
            )
        )
    else:
        allowed = await eligible(session, channel, everyone)
    found_names = await names(session, allowed)
    expanded: list[int] = []
    for one in people:
        if one > 0:
            expanded.append(one)
        else:
            expanded += sorted(
                (user_id for user_id in members.get(-one, set()) if user_id in allowed),
                key=lambda user_id: found_names.get(user_id, ""),
            )
    return list(dict.fromkeys(expanded))


async def department_rows(session: AsyncSession, query: str) -> list[dict[str, object]]:
    """사람 고르기에서 @소속으로 넣을 소속. 고르면 하위 소속까지 펼친다."""
    rows = await session.scalars(
        select(Department)
        .where(Department.name.contains(query.strip(), autoescape=True))
        .order_by(Department.name)
        .limit(5)
    )
    return [
        {
            "id": f"d{row.id}",
            "name": f"@{row.name}",
            "email": "",
            "department": "소속 전원(하위 소속 포함, 채널을 읽을 수 있는 사람만)",
        }
        for row in rows
    ]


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


def parse_start(start_date: str) -> date | None:
    start_date = start_date.strip()
    if not start_date:
        return None
    try:
        day = date.fromisoformat(start_date)
    except ValueError as error:
        raise TaskError("시작일 형식이 맞지 않습니다.") from error
    if not date(2000, 1, 1) <= day <= date(2100, 12, 31):
        raise TaskError("시작일 날짜가 맞지 않습니다.")
    return day


def check_period(start: date | None, due: date | None) -> None:
    if start is not None and due is not None and start > due:
        raise TaskError("시작일은 기한보다 늦을 수 없습니다.")


def day_text(day: date | None) -> str:
    return f"{day:%m-%d}({WEEKDAYS[day.weekday()]})" if day else "없음"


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
    post_id: int,
    actor_id: int,
    kind: str,
    before: str | None,
    after: str | None,
    note: str | None = None,
) -> None:
    session.add(
        TaskChange(
            post_id=post_id,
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
    parent: TaskDoc | None = None,
    start_date: str = "",
) -> TaskDoc:
    """parent를 주면 그 아래 하위 할 일이다. parent는 잠가서 넘긴다."""
    title = clean_title(title)
    day, hour = parse_due(due_date, due_time)
    start = parse_start(start_date)
    check_period(start, day)
    if parent is not None:
        check_child_room(parent)
        if len(await children(session, parent.post.id)) >= MAX_CHILDREN:
            raise TaskError(f"한 할 일 바로 아래에는 하위 할 일을 {MAX_CHILDREN}개까지 둡니다.")
    picked = await check_people(session, channel, owner_id, assignees)
    post = Post(channel_id=channel.id, author_id=author.id, body_md=body, title=title)
    session.add(post)
    await session.flush()
    task = Task(
        post_id=post.id,
        parent_id=parent.post.id if parent else None,
        depth=parent.task.depth + 1 if parent else 1,
        owner_id=owner_id,
        status="todo",
        start_date=start,
        due_date=day,
        due_time=hour,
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
        **({"start": start.isoformat()} if start else {}),
        **({"parent_post_id": parent.post.id} if parent else {}),
    )
    await notify.enqueue(session, "task_assigned", post.id, picked, author.id)
    await notify.enqueue(session, "task_owner", post.id, [owner_id], author.id)
    ancestors = [*parent.ancestors, parent.task] if parent else []
    if parent is not None:
        add_change(session, parent.post.id, author.id, "subtask", None, title)
        reopen_ancestors(session, ancestors, author.id, f"하위 할 일 '{title}'을(를) 더해")
    return TaskDoc(post, channel, task, picked, ancestors)


def check_child_room(parent: TaskDoc) -> None:
    if parent.task.depth >= MAX_DEPTH:
        raise TaskError(f"하위 할 일은 최상위를 포함해 {MAX_DEPTH}단계까지 둡니다.")
    if parent.task.status == "canceled":
        raise TaskError("취소한 할 일에는 하위 할 일을 더할 수 없습니다.", stale=True)


def may_add_child(parent: TaskDoc, user_id: int, can_write: bool) -> bool:
    return parent.task.depth < MAX_DEPTH and (
        can_write or parent.is_owner(user_id) or parent.is_assignee(user_id)
    )


def reopen_ancestors(
    session: AsyncSession, ancestors: Sequence[Task], actor_id: int, reason: str
) -> list[int]:
    """완료한 상위 아래에 끝나지 않은 하위가 생기면 상위를 진행 중으로 돌린다.

    바로 위부터 올라가며, 완료가 아닌 단계를 만나면 멈춘다.
    """
    reopened = []
    for row in reversed(ancestors):
        if row.status != "done":
            break
        row.status = "doing"
        row.requested_at = row.requested_by = None
        row.completed_at = row.completed_by = None
        add_change(
            session,
            row.post_id,
            actor_id,
            "status",
            STATUS_LABELS["done"],
            STATUS_LABELS["doing"],
            f"{reason} 진행 중으로 돌아갔습니다.",
        )
        record_audit(
            session,
            actor_id=actor_id,
            action="task.reopen",
            target_type="post",
            target_id=row.post_id,
            before="done",
            after="doing",
            note=reason,
        )
        reopened.append(row.post_id)
    return reopened


def may(doc: TaskDoc, action: Action, user_id: int, is_manager: bool) -> bool:
    owner = doc.is_owner(user_id)
    if action.who == "owner":
        return owner
    if action.who == "assignee":
        return doc.is_assignee(user_id) and not owner
    if action.who == "worker":
        return owner or doc.is_assignee(user_id)
    return owner or is_manager or doc.is_upper_owner(user_id)


def available_actions(doc: TaskDoc, user_id: int, is_manager: bool) -> list[tuple[str, Action]]:
    return [
        (key, action)
        for key, action in ACTIONS.items()
        if doc.task.status in action.sources and may(doc, action, user_id, is_manager)
    ]


async def change_status(
    session: AsyncSession,
    doc: TaskDoc,
    actor: User,
    key: str,
    expected: str,
    note: str = "",
    *,
    is_manager: bool = False,
) -> list[int]:
    """함께 바뀐 다른 할 일(상위·하위)의 번호를 돌려준다. 목록을 다시 그리는 데 쓴다."""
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
    if key in ("complete", "request") and (left := await open_children(session, doc.post.id)):
        raise TaskError(f"끝나지 않은 하위 할 일이 {left}개 있습니다. 하위를 먼저 끝내 주세요.")
    if key == "restore" and doc.parent is not None and doc.parent.status == "canceled":
        raise TaskError("상위 할 일이 취소되어 있습니다. 상위를 먼저 되살려 주세요.")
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
    if key == "start" and task.start_date is None:
        # 시작일을 정하지 않았으면 시작한 날(한국 시간)이 시작일이다.
        task.start_date = today()
        add_change(session, doc.post.id, actor.id, "start", None, day_text(task.start_date))
    add_change(
        session,
        doc.post.id,
        actor.id,
        "status",
        STATUS_LABELS[before],
        STATUS_LABELS[task.status],
        note if action.takes_note else None,
    )
    if key == "request":
        await notify.enqueue(session, "task_review", doc.post.id, [task.owner_id], actor.id)
    elif key == "return":
        await notify.enqueue(session, "task_returned", doc.post.id, doc.assignees, actor.id)
    elif key == "complete":
        await notify.enqueue(session, "task_done", doc.post.id, doc.assignees, actor.id)
    touched: list[int] = []
    if key == "cancel":
        touched = await cancel_below(session, doc, actor.id)
    elif key in ("reopen", "restore"):
        touched = reopen_ancestors(
            session, doc.ancestors, actor.id, f"하위 할 일 '{doc.post.title}'이(가) 다시 열려"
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
        **({"canceled_below": touched} if key == "cancel" and touched else {}),
    )
    return touched


async def cancel_below(session: AsyncSession, doc: TaskDoc, actor_id: int) -> list[int]:
    """끝나지 않은 아래 모든 하위를 함께 취소한다. 완료한 하위는 그대로 둔다."""
    ids = await descendant_ids(session, doc.post.id)
    if not ids:
        return []
    canceled = []
    for row in (await lock_tasks(session, ids)).values():
        if row.status not in OPEN_STATUSES:
            continue
        before = row.status
        row.status = "canceled"
        add_change(
            session,
            row.post_id,
            actor_id,
            "status",
            STATUS_LABELS[before],
            STATUS_LABELS["canceled"],
            f"상위 할 일 '{doc.post.title}'을(를) 취소해 함께 취소했습니다.",
        )
        canceled.append(row.post_id)
    return canceled


async def open_below(session: AsyncSession, post_id: int) -> int:
    """취소하면 함께 취소될 하위의 수."""
    ids = await descendant_ids(session, post_id)
    if not ids:
        return 0
    return (
        await session.scalar(
            select(func.count()).where(Task.post_id.in_(ids), Task.status.in_(OPEN_STATUSES))
        )
        or 0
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
        doc.post.id,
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
    await notify.enqueue(session, "task_assigned", doc.post.id, new, actor.id)
    return set(before) ^ set(after)


def may_change_owner(doc: TaskDoc, user_id: int, is_manager: bool) -> bool:
    return doc.is_owner(user_id) or doc.is_upper_owner(user_id) or is_manager


async def change_owner(
    session: AsyncSession, doc: TaskDoc, actor: User, owner_id: int, *, is_manager: bool
) -> set[int]:
    """현재 책임자가 넘기거나, 상위 할 일의 책임자나 그룹 관리자가 바꾼다(2절 #11)."""
    if not may_change_owner(doc, actor.id, is_manager):
        raise TaskError(
            "책임자는 현재 책임자, 상위 할 일의 책임자, 그룹 관리자가 바꿀 수 있습니다.",
            forbidden=True,
        )
    if doc.task.status in ("done", "canceled"):
        raise TaskError("끝난 할 일의 책임자는 바꿀 수 없습니다.", stale=True)
    before = doc.task.owner_id
    if owner_id == before:
        return set()
    if owner_id not in await eligible(session, doc.channel, {owner_id}):
        raise TaskError("책임자는 이 채널을 읽을 수 있는 사람이어야 합니다.")
    found = await names(session, {before, owner_id})
    doc.task.owner_id = owner_id
    add_change(session, doc.post.id, actor.id, "owner", found.get(before), found.get(owner_id))
    record_audit(
        session,
        actor_id=actor.id,
        action="task.owner",
        target_type="post",
        target_id=doc.post.id,
        before=before,
        after=owner_id,
        by_manager=is_manager and before != actor.id and not doc.is_upper_owner(actor.id),
        by_upper_owner=before != actor.id and doc.is_upper_owner(actor.id),
    )
    await notify.enqueue(session, "task_owner", doc.post.id, [owner_id], actor.id)
    return {before, owner_id}


# 옮기기: 한 단계 위로 올리거나, 같은 단계의 다른 할 일 아래로 내린다. 하위도 함께 옮긴다.


async def subtree_height(session: AsyncSession, doc: TaskDoc) -> int:
    """이 할 일부터 가장 깊은 하위까지의 단계 수. 하위가 없으면 1."""
    ids = await descendant_ids(session, doc.post.id)
    if not ids:
        return 1
    deepest = await session.scalar(select(func.max(Task.depth)).where(Task.post_id.in_(ids)))
    return deepest - doc.task.depth + 1


async def move_down_targets(session: AsyncSession, doc: TaskDoc) -> list[tuple[int, str]]:
    """아래로 내릴 때 새 상위가 될 수 있는 같은 단계의 할 일. 3단계를 넘으면 없다."""
    if doc.task.depth + await subtree_height(session, doc) > MAX_DEPTH:
        return []
    same_parent = (
        Task.parent_id.is_(None)
        if doc.task.parent_id is None
        else Task.parent_id == doc.task.parent_id
    )
    rows = await session.execute(
        select(Task.post_id, Post.title)
        .join(Post, Post.id == Task.post_id)
        .where(
            same_parent,
            Post.channel_id == doc.channel.id,
            Post.deleted_at.is_(None),
            Task.status != "canceled",
            Task.post_id != doc.post.id,
        )
        .order_by(Task.post_id)
    )
    return [(post_id, title or "") for post_id, title in rows]


async def move_task(
    session: AsyncSession,
    doc: TaskDoc,
    actor: User,
    direction: str,
    target_id: int | None,
    *,
    is_manager: bool,
) -> list[int]:
    """옮긴 할 일과 함께 바뀐 할 일 번호(이전·새 상위, 하위, 다시 열린 상위)를 돌려준다.

    옮길 수 있는 사람은 책임자를 바꿀 수 있는 사람이다. doc은 잠가서 넘긴다.
    """
    if not may_change_owner(doc, actor.id, is_manager):
        raise TaskError(
            "할 일은 책임자, 상위 할 일의 책임자, 그룹 관리자가 옮길 수 있습니다.", forbidden=True
        )
    if doc.task.status == "canceled":
        raise TaskError("취소한 할 일은 옮길 수 없습니다.", stale=True)
    old_parent = doc.parent
    if direction == "up":
        if old_parent is None:
            raise TaskError("최상위 할 일은 더 올릴 수 없습니다.", stale=True)
        new_ancestors = list(doc.ancestors[:-1])
        delta = -1
    elif direction == "down":
        if target_id not in dict(await move_down_targets(session, doc)):
            raise TaskError(
                "같은 단계의 할 일 아래로만 내릴 수 있고, "
                f"최상위를 포함해 {MAX_DEPTH}단계까지 둡니다.",
                stale=True,
            )
        target = (await lock_tasks(session, [target_id]))[target_id]
        new_ancestors = [*doc.ancestors, target]
        delta = 1
    else:
        raise TaskError("옮길 방향이 맞지 않습니다.")
    new_parent = new_ancestors[-1] if new_ancestors else None
    if new_parent is not None and len(await children(session, new_parent.post_id)) >= MAX_CHILDREN:
        raise TaskError(f"한 할 일 바로 아래에는 하위 할 일을 {MAX_CHILDREN}개까지 둡니다.")
    below = await descendant_ids(session, doc.post.id)
    for row in [doc.task, *(await lock_tasks(session, below)).values()]:
        row.depth += delta
    doc.task.parent_id = new_parent.post_id if new_parent else None
    titles = await post_titles(
        session, [row.post_id for row in (old_parent, new_parent) if row is not None]
    )
    before = titles.get(old_parent.post_id) if old_parent else None
    after = titles.get(new_parent.post_id) if new_parent else None
    add_change(session, doc.post.id, actor.id, "parent", before or "최상위", after or "최상위")
    record_audit(
        session,
        actor_id=actor.id,
        action="task.move",
        target_type="post",
        target_id=doc.post.id,
        before=old_parent.post_id if old_parent else None,
        after=new_parent.post_id if new_parent else None,
    )
    reopened: list[int] = []
    if doc.task.status in OPEN_STATUSES:
        reopened = reopen_ancestors(
            session, new_ancestors, actor.id, f"하위 할 일 '{doc.post.title}'이(가) 옮겨 와"
        )
    doc.ancestors = new_ancestors
    return [
        *(row.post_id for row in (old_parent, new_parent) if row is not None),
        *below,
        *reopened,
    ]


async def post_titles(session: AsyncSession, ids: Sequence[int]) -> dict[int, str]:
    if not ids:
        return {}
    rows = await session.execute(select(Post.id, Post.title).where(Post.id.in_(ids)))
    return {post_id: title or "" for post_id, title in rows}


async def edit_task(
    session: AsyncSession,
    doc: TaskDoc,
    actor: User,
    *,
    title: str,
    body: str,
    due_date: str,
    due_time: str,
    start_date: str = "",
) -> bool:
    """제목·본문은 작성자와 책임자가, 시작일·기한은 책임자가 고친다. 본문이 바뀌면 True."""
    owner = doc.is_owner(actor.id)
    if not (owner or doc.post.author_id == actor.id):
        raise TaskError("작성자와 책임자만 고칠 수 있습니다.", forbidden=True)
    if doc.task.status == "canceled":
        raise TaskError("취소한 할 일은 고칠 수 없습니다. 되살린 뒤에 고쳐 주세요.", stale=True)
    title = clean_title(title)
    day, hour = parse_due(due_date, due_time)
    start = parse_start(start_date)
    check_period(start, day)
    post, task = doc.post, doc.task
    if start != task.start_date:
        if not owner:
            raise TaskError("시작일은 책임자만 바꿀 수 있습니다.", forbidden=True)
        add_change(
            session, doc.post.id, actor.id, "start", day_text(task.start_date), day_text(start)
        )
        record_audit(
            session,
            actor_id=actor.id,
            action="task.start_date",
            target_type="post",
            target_id=post.id,
            before=str(task.start_date or ""),
            after=str(start or ""),
        )
        task.start_date = start
    if (day, hour) != (task.due_date, task.due_time):
        if not owner:
            raise TaskError("기한은 책임자만 바꿀 수 있습니다.", forbidden=True)
        add_change(
            session,
            doc.post.id,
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
        add_change(session, doc.post.id, actor.id, "title", post.title, title)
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
    if change.field == "approval":
        return f"{actor}님이 {change.after} 채널에 결재를 올렸습니다"
    if change.field == "approval_result":
        return f"{change.before} 채널의 결재가 {change.after}(으)로 끝났습니다"
    if change.field == "subtask":
        return f"{actor}님이 하위 할 일 '{change.after}'을(를) 더했습니다"
    if change.field == "event_cancel":
        return f"{actor}님이 일정을 취소했습니다"
    # 받침에 맞춘 조사를 붙여 둔다.
    label = {
        "assignees": "담당자를",
        "owner": "책임자를",
        "due": "기한을",
        "start": "시작일을",
        "title": "제목을",
        "period": "일시를",
        "location": "장소를",
        "attendees": "참석자를",
        "parent": "상위를",
    }.get(change.field, change.field)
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
    start: str = ""
    # 바로 아래 하위의 완료 수와 전체 수. 취소한 하위는 세지 않는다.
    done_children: int = 0
    total_children: int = 0
    # 하위 할 일이면 최상위부터 바로 위까지의 제목.
    path: list[str] = field(default_factory=list)
    # 채널 기준 단계(1~3). 목록에서 들여쓰기에 쓴다.
    level: int = 1
    # 보는 사람이 쓰레드를 마지막으로 본 뒤 남이 단 답글 수(thread_reads).
    new_replies: int = 0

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


# 사람으로 거르는 탭은 단계와 관계없이 그 사람의 할 일을 모두 보여준다(6절).
PERSON_TABS = ("mine", "owned", "review")


@dataclass
class TaskListing:
    tab: str
    tabs: list[tuple[str, str, int]]
    rows: list[TaskRow]
    page: int
    pages: int
    # 참이면 하위를 들여써 보여준다. 사람으로 거르는 탭은 상위 경로를 단 평평한 목록이다.
    tree: bool = True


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


def visible_tasks(channel: Channel, access: ChannelAccess, user_id: int, *, top_only: bool = True):
    """쓰기만 있는 사람은 자기가 올린 할 일만 본다."""
    query = (
        select(Task, Post)
        .join(Post, Post.id == Task.post_id)
        .where(Post.channel_id == channel.id, Post.deleted_at.is_(None))
    )
    if top_only:
        query = query.where(Task.parent_id.is_(None))
    if not access.read:
        query = query.where(Post.author_id == user_id)
    return query


async def build_rows(
    session: AsyncSession,
    pairs: Sequence[tuple[Task, Post]],
    user_id: int,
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
    progress: dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for parent_id, child_status in await session.execute(
        select(Task.parent_id, Task.status)
        .join(Post, Post.id == Task.post_id)
        .where(Task.parent_id.in_(ids), Post.deleted_at.is_(None), Task.status != "canceled")
    ):
        progress[parent_id][1] += 1
        progress[parent_id][0] += child_status == "done"
    paths = await title_paths(session, [task for task, _ in pairs if task.parent_id is not None])
    fresh = await new_reply_counts(session, ids, user_id)
    at = now()
    return [
        TaskRow(
            post_id=task.post_id,
            title=post.title or "",
            status=task.status,
            owner_name=found.get(task.owner_id, ""),
            assignee_names=[found.get(one, "") for one in people[task.post_id]],
            due=due_text(task.due_date, task.due_time) if task.due_date else "",
            start=day_text(task.start_date) if task.start_date else "",
            overdue=is_overdue(task, at),
            reply_count=replies.get(task.post_id, 0),
            mine=user_id == task.owner_id or user_id in people[task.post_id],
            done_children=progress[task.post_id][0] if task.post_id in progress else 0,
            total_children=progress[task.post_id][1] if task.post_id in progress else 0,
            path=paths.get(task.post_id, []),
            level=task.depth,
            new_replies=fresh.get(task.post_id, 0),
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
    # 일정은 목록에 두지 않고 달력에만 보인다.
    tab = tab if tab in TABS else "open"
    counts = await task_tab_counts(session, channel, access, user_id)
    total = counts[tab]
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(page, 1), pages)
    # 기한 순. 기한 없는 할 일은 아래, 같은 기한이면 먼저 올린 순.
    pairs = (
        await session.execute(
            visible_tasks(channel, access, user_id, top_only=tab not in PERSON_TABS)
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
    tree = tab not in PERSON_TABS
    if tree:
        # 최상위 할 일 아래에 하위를 트리 순서로 들여써 보여준다. 쪽 나눔은 최상위 기준이다.
        pairs = await with_descendants(session, pairs, tab in ("canceled", "all"))
    return TaskListing(
        tab=tab,
        tabs=[(key, label, counts[key]) for key, label in TABS.items()],
        rows=await build_rows(session, pairs, user_id),
        page=page,
        pages=pages,
        tree=tree,
    )


async def task_tab_counts(
    session: AsyncSession, channel: Channel, access: ChannelAccess, user_id: int
) -> dict[str, int]:
    counts = {}
    for key in TABS:
        query = visible_tasks(channel, access, user_id, top_only=key not in PERSON_TABS)
        counts[key] = (
            await session.scalar(
                select(func.count()).select_from(
                    query.where(tab_condition(key, user_id)).subquery()
                )
            )
            or 0
        )
    return counts


async def with_descendants(
    session: AsyncSession, tops: Sequence[tuple[Task, Post]], include_canceled: bool
) -> list[tuple[Task, Post]]:
    """최상위마다 그 아래 하위를 먼저 만든 순서로 붙인다. 취소한 하위는 취소·전체 탭에서만."""
    by_parent: dict[int, list[tuple[Task, Post]]] = defaultdict(list)
    level = [task.post_id for task, _ in tops]
    while level:
        query = (
            select(Task, Post)
            .join(Post, Post.id == Task.post_id)
            .where(Task.parent_id.in_(level), Post.deleted_at.is_(None))
            .order_by(Task.post_id)
        )
        if not include_canceled:
            query = query.where(Task.status != "canceled")
        found = (await session.execute(query)).all()
        for task, post in found:
            by_parent[task.parent_id].append((task, post))
        level = [task.post_id for task, _ in found]
    ordered: list[tuple[Task, Post]] = []

    def walk(pair: tuple[Task, Post]) -> None:
        ordered.append(pair)
        for child in by_parent[pair[0].post_id]:
            walk(child)

    for pair in tops:
        walk(pair)
    return ordered


async def task_row(session: AsyncSession, post: Post, user_id: int) -> TaskRow | None:
    task = await session.get(Task, post.id)
    if task is None:
        return None
    (row,) = await build_rows(session, [(task, post)], user_id)
    return row


async def title_paths(session: AsyncSession, tasks: Sequence[Task]) -> dict[int, list[str]]:
    """하위 할 일마다 최상위부터 바로 위까지의 제목. 위로 두 단계까지만 올라간다."""
    parents = {task.parent_id for task in tasks if task.parent_id is not None}
    rows = {
        task.post_id: (task.parent_id, title)
        for task, title in await session.execute(
            select(Task, Post.title)
            .join(Post, Post.id == Task.post_id)
            .where(Task.post_id.in_(parents))
        )
    }
    grand = {parent for parent, _ in rows.values() if parent is not None} - rows.keys()
    if grand:
        rows |= {
            task.post_id: (task.parent_id, title)
            for task, title in await session.execute(
                select(Task, Post.title)
                .join(Post, Post.id == Task.post_id)
                .where(Task.post_id.in_(grand))
            )
        }
    paths = {}
    for task in tasks:
        path, current = [], task.parent_id
        while current is not None and current in rows:
            parent, title = rows[current]
            path.insert(0, title or "")
            current = parent
        paths[task.post_id] = path
    return paths


@dataclass
class TreeRow:
    """할 일 화면의 하위 할 일 트리 한 줄."""

    row: TaskRow
    level: int
    actions: list[tuple[str, Action]]
    last: bool


async def subtree(
    session: AsyncSession, doc: TaskDoc, user_id: int, is_manager: bool
) -> list[TreeRow]:
    """이 할 일 아래의 모든 하위를 트리 순서로. 트리에서 바로 누를 수 있는 동작도 붙인다."""
    found: list[tuple[Task, Post, int, bool]] = []

    async def walk(parent_id: int, level: int) -> None:
        pairs = (
            await session.execute(
                select(Task, Post)
                .join(Post, Post.id == Task.post_id)
                .where(Task.parent_id == parent_id, Post.deleted_at.is_(None))
                .order_by(Task.post_id)
            )
        ).all()
        for index, (task, post) in enumerate(pairs):
            found.append((task, post, level, index == len(pairs) - 1))
            await walk(task.post_id, level + 1)

    await walk(doc.post.id, 1)
    if not found:
        return []
    rows = await build_rows(session, [(task, post) for task, post, _, _ in found], user_id)
    assigned: dict[int, list[int]] = defaultdict(list)
    for post_id, assignee in await session.execute(
        select(TaskAssignee.post_id, TaskAssignee.user_id).where(
            TaskAssignee.post_id.in_([task.post_id for task, *_ in found])
        )
    ):
        assigned[post_id].append(assignee)
    chain = {doc.post.id: [*doc.ancestors, doc.task]}
    tree = []
    for (task, post, level, last), row in zip(found, rows, strict=True):
        chain[task.post_id] = [*chain[task.parent_id], task]
        child = TaskDoc(post, doc.channel, task, assigned[task.post_id], chain[task.parent_id])
        # 트리에서는 사유가 필요 없는 동작만 바로 한다.
        # 취소는 함께 취소되는 하위가 있을 수 있어 그 할 일 화면에서 한다.
        actions = [
            (key, action)
            for key, action in available_actions(child, user_id, is_manager)
            if not action.needs_note and key != "cancel"
        ]
        tree.append(TreeRow(row, level, actions, last))
    return tree


async def ancestor_links(session: AsyncSession, doc: TaskDoc) -> list[tuple[int, str]]:
    """할 일 화면 위쪽의 상위 경로. 최상위부터."""
    if not doc.ancestors:
        return []
    ids = [row.post_id for row in doc.ancestors]
    titles = dict(
        (await session.execute(select(Post.id, Post.title).where(Post.id.in_(ids)))).all()
    )
    return [(post_id, titles.get(post_id) or "") for post_id in ids]


def later_than_parent(doc: TaskDoc) -> bool:
    """상위 기한보다 늦은 기한. 막지 않고 알리기만 한다(6절)."""
    parent = doc.parent
    if parent is None or parent.due_date is None or doc.task.due_date is None:
        return False
    mine = datetime.combine(doc.task.due_date, doc.task.due_time or time.max)
    theirs = datetime.combine(parent.due_date, parent.due_time or time.max)
    return mine > theirs
