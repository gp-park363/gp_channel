"""할 일·일정 채널의 보드와 달력(task_channel.md 9절). 목록은 tasks.task_list가 만든다."""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.templating import LOCAL_TZ
from app.models import Channel, ScheduleEvent, Task, TaskAssignee
from app.services.events import local, visible_events
from app.services.permissions import ChannelAccess
from app.services.tasks import (
    ACTIONS,
    STATUS_LABELS,
    WEEKDAYS,
    TaskRow,
    build_rows,
    now,
    today,
    visible_tasks,
)

VIEWS = {"list": "목록", "board": "보드", "calendar": "달력"}
BOARD_COLUMNS = ("todo", "doing", "review", "done")
DONE_DAYS = 14
DAY_ITEMS = 3


def pick_view(asked: str | None, channel: Channel) -> str:
    if asked in VIEWS:
        return asked
    return channel.default_view if channel.default_view in VIEWS else "list"


# 보드


@dataclass
class BoardColumn:
    status: str
    label: str
    rows: list[TaskRow]


@dataclass
class Board:
    columns: list[BoardColumn]
    mine: bool


async def board(
    session: AsyncSession, channel: Channel, access: ChannelAccess, user_id: int, mine: bool
) -> Board:
    """상태별 네 칸. 하위 할 일도 한 장씩 놓고 상위 경로를 단다. 완료는 최근 14일만."""
    since = now() - timedelta(days=DONE_DAYS)
    query = visible_tasks(channel, access, user_id, top_only=False).where(
        or_(
            Task.status.in_(("todo", "doing", "review")),
            and_(Task.status == "done", Task.completed_at >= since),
        )
    )
    if mine:
        query = query.where(
            or_(
                Task.owner_id == user_id,
                Task.post_id.in_(
                    select(TaskAssignee.post_id).where(TaskAssignee.user_id == user_id)
                ),
            )
        )
    pairs = (
        await session.execute(
            query.order_by(Task.due_date.nulls_last(), Task.due_time.nulls_last(), Task.post_id)
        )
    ).all()
    rows = await build_rows(session, pairs, user_id, access.write)
    by_status: dict[str, list[TaskRow]] = defaultdict(list)
    for row in rows:
        by_status[row.status].append(row)
    return Board(
        [BoardColumn(key, STATUS_LABELS[key], by_status[key]) for key in BOARD_COLUMNS], mine
    )


# 끌어 놓은 칸을 상태 동작으로 바꾼다. 없는 짝은 옮길 수 없다(예: 진행 중 → 할 일).
MOVES = {
    ("todo", "doing"): "start",
    ("todo", "review"): "request",
    ("doing", "review"): "request",
    ("todo", "done"): "complete",
    ("doing", "done"): "complete",
    ("review", "done"): "complete",
    ("review", "doing"): "return",
    ("done", "doing"): "reopen",
}


def move_action(before: str, after: str) -> str | None:
    return MOVES.get((before, after))


def needs_note(action: str) -> bool:
    return ACTIONS[action].needs_note


# 달력


@dataclass
class DayItem:
    kind: str  # event, task
    post_id: int
    title: str
    label: str  # 시각, 종일, 상태 등
    starts_here: bool = True
    done: bool = False


@dataclass
class Day:
    day: date
    in_month: bool
    is_today: bool
    items: list[DayItem] = field(default_factory=list)

    @property
    def weekday(self) -> str:
        return WEEKDAYS[self.day.weekday()]

    @property
    def shown(self) -> list[DayItem]:
        return self.items[:DAY_ITEMS]

    @property
    def more(self) -> int:
        return max(0, len(self.items) - DAY_ITEMS)


@dataclass
class Calendar:
    month: date
    weeks: list[list[Day]]
    week: list[Day]
    week_start: date

    @property
    def title(self) -> str:
        return f"{self.month:%Y년 %m월}"

    @property
    def previous(self) -> str:
        return f"{(self.month - timedelta(days=1)):%Y-%m}"

    @property
    def previous_week(self) -> date:
        return self.week_start - timedelta(days=7)

    @property
    def next_week(self) -> date:
        return self.week_start + timedelta(days=7)

    @property
    def following(self) -> str:
        return f"{(self.month + timedelta(days=32)).replace(day=1):%Y-%m}"


def parse_month(value: str | None) -> date:
    try:
        year, month = (int(part) for part in (value or "").split("-"))
        return date(year, month, 1)
    except ValueError:
        return today().replace(day=1)


def parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def sunday_on_or_before(day: date) -> date:
    return day - timedelta(days=(day.weekday() + 1) % 7)


async def day_items(
    session: AsyncSession,
    channel: Channel,
    access: ChannelAccess,
    user_id: int,
    first: date,
    last: date,
) -> dict[date, list[DayItem]]:
    """first부터 last까지 날짜마다 일정과 기한이 있는 할 일. 취소한 것은 뺀다."""
    found: dict[date, list[DayItem]] = defaultdict(list)
    start, end = local(first), local(last + timedelta(days=1))
    events = (
        await session.execute(
            visible_events(channel, access, user_id)
            .where(
                ScheduleEvent.starts_at < end,
                ScheduleEvent.ends_at > start,
                ScheduleEvent.canceled_at.is_(None),
            )
            .order_by(ScheduleEvent.all_day.desc(), ScheduleEvent.starts_at)
        )
    ).all()
    for event, post in events:
        begin = event.starts_at.astimezone(LOCAL_TZ)
        finish = event.ends_at.astimezone(LOCAL_TZ) - timedelta(microseconds=1)
        current = max(begin.date(), first)
        while current <= min(finish.date(), last):
            starts_here = current == begin.date()
            label = "종일" if event.all_day else (f"{begin:%H:%M}" if starts_here else "이어짐")
            found[current].append(
                DayItem("event", event.post_id, post.title or "", label, starts_here)
            )
            current += timedelta(days=1)
    tasks = (
        await session.execute(
            visible_tasks(channel, access, user_id, top_only=False)
            .where(
                Task.due_date >= first,
                Task.due_date <= last,
                Task.status != "canceled",
            )
            .order_by(Task.due_time.nulls_last(), Task.post_id)
        )
    ).all()
    for task, post in tasks:
        label = f"{task.due_time:%H:%M} 기한" if task.due_time else "기한"
        found[task.due_date].append(
            DayItem("task", task.post_id, post.title or "", label, done=task.status == "done")
        )
    return found


async def calendar(
    session: AsyncSession,
    channel: Channel,
    access: ChannelAccess,
    user_id: int,
    month: date,
    week_of: date | None = None,
) -> Calendar:
    """일요일부터 시작하는 월간 달력과, 휴대폰에서 보여줄 한 주."""
    first = sunday_on_or_before(month)
    next_month = (month + timedelta(days=32)).replace(day=1)
    last = sunday_on_or_before(next_month - timedelta(days=1)) + timedelta(days=6)
    current = today()
    if week_of is None:
        week_of = current if month <= current < next_month else month
    week_start = sunday_on_or_before(week_of)
    items = await day_items(
        session,
        channel,
        access,
        user_id,
        min(first, week_start),
        max(last, week_start + timedelta(days=6)),
    )

    def make(day: date) -> Day:
        return Day(day, day.month == month.month, day == current, items.get(day, []))

    weeks = []
    day = first
    while day <= last:
        weeks.append([make(day + timedelta(days=offset)) for offset in range(7)])
        day += timedelta(days=7)
    week = [make(week_start + timedelta(days=offset)) for offset in range(7)]
    return Calendar(month, weeks, week, week_start)


async def one_day(
    session: AsyncSession, channel: Channel, access: ChannelAccess, user_id: int, day: date
) -> Day:
    items = await day_items(session, channel, access, user_id, day, day)
    return Day(day, True, day == today(), items.get(day, []))
