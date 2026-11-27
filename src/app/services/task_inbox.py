"""내 할 일 화면의 할 일·일정 묶음과 개수, 오전 8시·오후 1시 모아 보기 알림(task_channel.md 9·10절).

모두 읽기 권한이 있는 할 일·일정 채널의 것만 센다. 채널 권한을 잃으면 바로 빠진다.
"""

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.templating import LOCAL_TZ
from app.models import (
    Channel,
    EventAttendee,
    Post,
    PushOutbox,
    ScheduleEvent,
    Task,
    TaskAssignee,
    TaskDigestRun,
    User,
    WorkspaceGroup,
)
from app.services import push
from app.services.events import EventRow, build_event_rows, local
from app.services.permissions import Authorizer, access_for_users, is_closed
from app.services.realtime import NOTIFY_CHANNEL
from app.services.tasks import OPEN_STATUSES, TaskRow, build_rows, eligible, is_overdue, now

WORKING = ("todo", "doing")
WEEK_DAYS = 7


async def readable_channels(session: AsyncSession, authz: Authorizer) -> dict[int, Channel]:
    """이 사람이 읽을 수 있는 할 일·일정 채널."""
    channels = await session.scalars(
        select(Channel)
        .join(WorkspaceGroup, WorkspaceGroup.id == Channel.group_id)
        .where(Channel.type == "task", WorkspaceGroup.archived_at.is_(None))
    )
    found = {}
    for channel in channels:
        if not is_closed(channel) and (await authz.access(channel)).read:
            found[channel.id] = channel
    return found


def live_tasks(channel_ids: Sequence[int]):
    return (
        select(Task, Post)
        .join(Post, Post.id == Task.post_id)
        .where(Post.channel_id.in_(channel_ids), Post.deleted_at.is_(None))
    )


def assigned_to(user_id: int):
    return Task.post_id.in_(select(TaskAssignee.post_id).where(TaskAssignee.user_id == user_id))


def by_due():
    return (Task.due_date.nulls_last(), Task.due_time.nulls_last(), Task.post_id)


@dataclass
class InboxRow:
    row: TaskRow
    channel: Channel
    # 맡은 할 일: overdue, today, week, later, none / 책임 할 일: 손댈 까닭
    bucket: str
    counted: bool


@dataclass
class EventItem:
    row: EventRow
    channel: Channel
    counted: bool


@dataclass
class Inbox:
    assigned: list[InboxRow]
    owned: list[InboxRow]
    events: list[EventItem]
    orphans: list["Orphan"]

    @property
    def count(self) -> int:
        return (
            sum(row.counted for row in self.assigned)
            + sum(row.counted for row in self.owned)
            + sum(item.counted for item in self.events)
            + len(self.orphans)
        )


def bucket_of(task: Task, today: date, at: datetime) -> str:
    if task.due_date is None:
        return "none"
    if is_overdue(task, at):
        return "overdue"
    if task.due_date == today:
        return "today"
    if task.due_date < today + timedelta(days=WEEK_DAYS):
        return "week"
    return "later"


BUCKET_ORDER = {"overdue": 0, "today": 1, "week": 2, "later": 3, "none": 4}


async def my_assigned(
    session: AsyncSession, user_id: int, channels: dict[int, Channel], can_write: dict[int, bool]
) -> list[InboxRow]:
    """내가 담당자이고 끝나지 않은 할 일. 완료 요청한 것은 남기되 세지 않는다."""
    if not channels:
        return []
    pairs = (
        await session.execute(
            live_tasks(list(channels))
            .where(assigned_to(user_id), Task.status.in_(OPEN_STATUSES))
            .order_by(*by_due())
        )
    ).all()
    at = now()
    today = at.astimezone(LOCAL_TZ).date()
    rows = []
    for (task, post), row in zip(pairs, await build_rows(session, pairs, user_id), strict=True):
        bucket = bucket_of(task, today, at)
        counted = task.status in WORKING and bucket in ("overdue", "today")
        rows.append(InboxRow(row, channels[post.channel_id], bucket, counted))
    for item in rows:
        item.row.can_add_child = item.row.can_add_child and can_write.get(item.channel.id, False)
    return sorted(rows, key=lambda item: BUCKET_ORDER[item.bucket])


async def my_owned(
    session: AsyncSession, user_id: int, channels: dict[int, Channel]
) -> list[InboxRow]:
    """내가 책임자이고 담당자는 아닌 할 일 중 손댈 것(9절)."""
    if not channels:
        return []
    pairs = (
        await session.execute(
            live_tasks(list(channels))
            .where(
                Task.owner_id == user_id,
                ~assigned_to(user_id),
                Task.status.in_(OPEN_STATUSES),
            )
            .order_by(*by_due())
        )
    ).all()
    if not pairs:
        return []
    ids = [task.post_id for task, _ in pairs]
    people: dict[int, list[int]] = defaultdict(list)
    for post_id, assignee in await session.execute(
        select(TaskAssignee.post_id, TaskAssignee.user_id).where(TaskAssignee.post_id.in_(ids))
    ):
        people[post_id].append(assignee)
    children: dict[int, list[str]] = defaultdict(list)
    for parent_id, status in await session.execute(
        select(Task.parent_id, Task.status)
        .join(Post, Post.id == Task.post_id)
        .where(Task.parent_id.in_(ids), Post.deleted_at.is_(None))
    ):
        children[parent_id].append(status)
    at = now()
    found = []
    rows = await build_rows(session, pairs, user_id)
    for (task, post), row in zip(pairs, rows, strict=True):
        channel = channels[post.channel_id]
        allowed = await eligible(session, channel, people[task.post_id])
        reasons = []
        if task.status == "review":
            reasons.append("review")
        if is_overdue(task, at):
            reasons.append("overdue")
        if any(one not in allowed for one in people[task.post_id]):
            reasons.append("check")
        kids = children.get(task.post_id, [])
        if kids and all(status in ("done", "canceled") for status in kids):
            reasons.append("children_done")
        if reasons:
            counted = bool({"review", "overdue", "check"} & set(reasons))
            found.append(InboxRow(row, channel, reasons[0], counted))
    order = {"review": 0, "check": 1, "overdue": 2, "children_done": 3}
    return sorted(found, key=lambda item: order[item.bucket])


async def my_events(
    session: AsyncSession, user_id: int, channels: dict[int, Channel]
) -> list[EventItem]:
    """내가 참석자이거나 올린 오늘·이번 주 일정. 응답하지 않은 오늘 일정만 센다."""
    if not channels:
        return []
    today = now().astimezone(LOCAL_TZ).date()
    end = local(today + timedelta(days=WEEK_DAYS))
    invited = select(EventAttendee.post_id).where(EventAttendee.user_id == user_id)
    pairs = (
        await session.execute(
            select(ScheduleEvent, Post)
            .join(Post, Post.id == ScheduleEvent.post_id)
            .where(
                Post.channel_id.in_(list(channels)),
                Post.deleted_at.is_(None),
                ScheduleEvent.canceled_at.is_(None),
                ScheduleEvent.starts_at < end,
                ScheduleEvent.ends_at > now(),
                or_(ScheduleEvent.post_id.in_(invited), Post.author_id == user_id),
            )
            .order_by(ScheduleEvent.starts_at)
        )
    ).all()
    rows = await build_event_rows(session, pairs, user_id)
    tomorrow = local(today + timedelta(days=1))
    return [
        EventItem(
            row,
            channels[post.channel_id],
            row.invited and row.mine is None and event.starts_at < tomorrow,
        )
        for (event, post), row in zip(pairs, rows, strict=True)
    ]


@dataclass
class Orphan:
    """책임자가 비활성이거나 채널 권한을 잃은 할 일.

    그룹 관리자가 제목과 사람만 보고 책임자를 정한다.
    """

    post_id: int
    title: str
    channel: Channel
    owner_name: str
    reason: str


async def orphan_tasks(session: AsyncSession, group_ids: Sequence[int]) -> list[Orphan]:
    if not group_ids:
        return []
    rows = (
        await session.execute(
            select(Task, Post, Channel, User)
            .join(Post, Post.id == Task.post_id)
            .join(Channel, Channel.id == Post.channel_id)
            .join(User, User.id == Task.owner_id)
            .where(
                Channel.group_id.in_(group_ids),
                Channel.type == "task",
                Post.deleted_at.is_(None),
                Task.status.in_(OPEN_STATUSES),
            )
            .order_by(Channel.name, Task.post_id)
        )
    ).all()
    found = []
    by_channel: dict[int, list[tuple[Task, Post, Channel, User]]] = defaultdict(list)
    for row in rows:
        by_channel[row[2].id].append(row)
    for items in by_channel.values():
        channel = items[0][2]
        if is_closed(channel):
            continue
        access = await access_for_users(session, channel, {owner.id for *_, owner in items})
        for task, post, _, owner in items:
            if not owner.is_active:
                found.append(Orphan(task.post_id, post.title or "", channel, owner.name, "비활성"))
            elif not access[owner.id].read:
                found.append(
                    Orphan(task.post_id, post.title or "", channel, owner.name, "채널 권한 없음")
                )
    return found


async def inbox(session: AsyncSession, authz: Authorizer) -> Inbox:
    channels = await readable_channels(session, authz)
    can_write = {
        channel_id: (await authz.access(channel)).write for channel_id, channel in channels.items()
    }
    user_id = authz.user.id
    return Inbox(
        await my_assigned(session, user_id, channels, can_write),
        await my_owned(session, user_id, channels),
        await my_events(session, user_id, channels),
        await orphan_tasks(session, await authz.managed_group_ids()),
    )


# 오전 8시·오후 1시 모아 보기(10절)

SLOTS = {"morning": time(8, 0), "afternoon": time(13, 0)}
# 서버가 그 시각에 꺼져 있었으면 이 시간 안에서만 늦게라도 보낸다.
LATE_LIMIT = timedelta(hours=3)
DIGEST_KIND = "task_digest"


@dataclass(frozen=True)
class Digest:
    slot: str
    overdue: int = 0
    today: int = 0
    tomorrow: int = 0
    events: int = 0

    @property
    def empty(self) -> bool:
        return not (self.overdue or self.today or self.tomorrow or self.events)

    @property
    def title(self) -> str:
        if self.slot == "morning":
            return "오늘 챙길 할 일과 일정이 있습니다"
        return "오늘·내일 마무리할 할 일이 있습니다"

    @property
    def body(self) -> str:
        """잠금 화면에 보이므로 제목 없이 개수만 싣는다."""
        if self.slot == "morning":
            parts = [
                ("기한 지남", self.overdue),
                ("오늘까지", self.today),
                ("오늘 일정", self.events),
            ]
        else:
            parts = [
                ("오늘까지", self.today),
                ("내일까지", self.tomorrow),
                ("내일 일정", self.events),
            ]
        return " · ".join(f"{label} {count}" for label, count in parts if count)


def mine_open(user_id: int):
    """담당자는 아직 완료 요청하지 않은 할 일, 책임자는 끝나지 않은 할 일(완료 요청 포함)."""
    return or_(
        assigned_to(user_id) & Task.status.in_(WORKING),
        (Task.owner_id == user_id) & Task.status.in_(OPEN_STATUSES),
    )


async def digest_for(session: AsyncSession, user: User, slot: str, at: datetime) -> Digest:
    """보내기 직전에 다시 센다. 그 사이 끝낸 일은 빠진다."""
    channels = await readable_channels(session, Authorizer(session, user))
    if not channels:
        return Digest(slot)
    today = at.astimezone(LOCAL_TZ).date()
    tasks = (
        await session.execute(
            live_tasks(list(channels)).where(
                mine_open(user.id),
                Task.due_date.is_not(None),
                Task.due_date <= today + timedelta(days=1),
            )
        )
    ).all()
    overdue = sum(is_overdue(task, at) for task, _ in tasks)
    due_today = sum(task.due_date == today for task, _ in tasks)
    due_tomorrow = sum(task.due_date == today + timedelta(days=1) for task, _ in tasks)
    day = today if slot == "morning" else today + timedelta(days=1)
    events = await session.scalar(
        select(func.count())
        .select_from(ScheduleEvent)
        .join(Post, Post.id == ScheduleEvent.post_id)
        .join(EventAttendee, EventAttendee.post_id == ScheduleEvent.post_id)
        .where(
            Post.channel_id.in_(list(channels)),
            Post.deleted_at.is_(None),
            ScheduleEvent.canceled_at.is_(None),
            EventAttendee.user_id == user.id,
            or_(EventAttendee.response.is_(None), EventAttendee.response != "no"),
            ScheduleEvent.starts_at < local(day + timedelta(days=1)),
            ScheduleEvent.ends_at > max(local(day), at),
        )
    )
    if slot == "morning":
        # 오늘까지는 아직 기한이 지나지 않은 오늘 할 일이다.
        today_open = sum(task.due_date == today and not is_overdue(task, at) for task, _ in tasks)
        return Digest(slot, overdue=overdue, today=today_open, events=events or 0)
    return Digest(slot, today=due_today, tomorrow=due_tomorrow, events=events or 0)


async def digest_candidates(session: AsyncSession, day: date, slot: str) -> set[int]:
    """받을 만한 사람. 권한과 개수는 보내기 직전에 다시 판정한다."""
    last = day + timedelta(days=1)
    due = select(Task.post_id).where(
        Task.due_date.is_not(None), Task.due_date <= last, Task.status.in_(OPEN_STATUSES)
    )
    owners = set(await session.scalars(select(Task.owner_id).where(Task.post_id.in_(due))))
    assignees = set(
        await session.scalars(
            select(TaskAssignee.user_id)
            .join(Task, Task.post_id == TaskAssignee.post_id)
            .where(Task.post_id.in_(due), Task.status.in_(WORKING))
        )
    )
    event_day = day if slot == "morning" else last
    attendees = set(
        await session.scalars(
            select(EventAttendee.user_id)
            .join(ScheduleEvent, ScheduleEvent.post_id == EventAttendee.post_id)
            .where(
                ScheduleEvent.canceled_at.is_(None),
                ScheduleEvent.starts_at < local(event_day + timedelta(days=1)),
                ScheduleEvent.ends_at > local(event_day),
            )
        )
    )
    return owners | assignees | attendees


async def run_digest(session: AsyncSession, at: datetime | None = None) -> int:
    """지금이 모아 보기 시각을 지났고 아직 넣지 않았으면 넣는다. 넣은 사람 수를 돌려준다."""
    at = at or datetime.now(UTC)
    if not push.enabled():
        return 0
    local_now = at.astimezone(LOCAL_TZ)
    day = local_now.date()
    total = 0
    for slot, hour in SLOTS.items():
        start = datetime.combine(day, hour, tzinfo=LOCAL_TZ)
        if not start <= local_now < start + LATE_LIMIT:
            continue
        claimed = await session.scalar(
            insert(TaskDigestRun)
            .values(day=day, slot=slot)
            .on_conflict_do_nothing()
            .returning(TaskDigestRun.slot)
        )
        if claimed is None:
            continue
        users = sorted(await digest_candidates(session, day, slot))
        if users:
            await session.execute(
                insert(PushOutbox)
                .values(
                    [
                        {
                            "user_id": user_id,
                            "kind": DIGEST_KIND,
                            # 특정 글이 없다. 0이면 모아 보기이고, 회차는 dedupe_key에 있다.
                            "post_id": 0,
                            "actor_id": None,
                            "dedupe_key": f"digest:{day.isoformat()}:{slot}:{user_id}",
                            "attempts": 0,
                        }
                        for user_id in users
                    ]
                )
                .on_conflict_do_nothing()
            )
            await session.execute(select(func.pg_notify(NOTIFY_CHANNEL, json.dumps({"push": 1}))))
        total += len(users)
    await session.commit()
    return total


def digest_slot(dedupe_key: str) -> str:
    return dedupe_key.split(":")[2]
