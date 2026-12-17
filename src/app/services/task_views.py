"""할 일 채널의 보드와 달력, 일정 메뉴의 달력(task_channel.md 9절). 목록은 tasks.task_list가 만든다.

달력은 일정과 할 일을 고르는 쿼리를 받아 그린다. 채널 달력은 그 채널의 할 일만,
일정 메뉴의 달력은 내 일정과 내가 책임자·담당자인 할 일을 놓는다.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from functools import cache

import holidays
from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.templating import LOCAL_TZ
from app.models import Channel, Post, ScheduleEvent, Task, TaskAssignee
from app.services.events import local, my_events
from app.services.permissions import ChannelAccess
from app.services.tasks import (
    ACTIONS,
    STATUS_LABELS,
    WEEKDAYS,
    TaskRow,
    build_rows,
    is_overdue,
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
    rows = await build_rows(session, pairs, user_id)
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
    # 할 일이 그날 어떤 단계인지: start(시작), progress(진행), due(마감),
    # overdue(기한 지남), done(종료). 일정은 event다.
    phase: str = "event"


# 같은 날 한 할 일이 여러 단계에 걸리면 앞의 것 하나만 보여준다.
PHASE_ORDER = {"done": 0, "overdue": 1, "due": 2, "start": 3, "progress": 4}
PHASE_LABELS = {
    "start": "시작",
    "progress": "진행",
    "due": "마감",
    "overdue": "기한 지남",
    "done": "종료",
}


# 이름을 줄여 보여준다. 나머지는 holidays 패키지의 한국어 이름 그대로.
HOLIDAY_NAMES = {"신정연휴": "신정"}


@cache
def holidays_of(year: int) -> dict[date, str]:
    """그해 대한민국 공휴일(대체 공휴일, 선거일 포함). 회사 휴무일은 넣지 않는다."""
    table = holidays.KR(years=year, language="ko")
    return {day: HOLIDAY_NAMES.get(name, name) for day, name in table.items()}


def holiday_name(day: date) -> str | None:
    return holidays_of(day.year).get(day)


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
    def holiday(self) -> str | None:
        return holiday_name(self.day)

    @property
    def tone(self) -> str:
        """달력 칸의 글자색: 일요일·공휴일은 빨강, 토요일은 파랑."""
        if self.day.weekday() == 6 or self.holiday:
            return "is-off"
        return "is-sat" if self.day.weekday() == 5 else ""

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
    # month: 월간 달력, week: 주간 달력(칸마다 모두 보여준다)
    mode: str = "month"

    @property
    def week_title(self) -> str:
        end = self.week_start + timedelta(days=6)
        return f"{self.week_start:%Y년 %m월 %d일} ~ {end:%m월 %d일}"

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


@dataclass
class Sources:
    """달력에 놓을 일정과 할 일의 쿼리. 둘 다 (행, 글) 짝을 고른다. 일정이 None이면 할 일만."""

    tasks: Select
    events: Select | None = None


def channel_sources(channel: Channel, access: ChannelAccess, user_id: int) -> Sources:
    return Sources(visible_tasks(channel, access, user_id, top_only=False))


def my_sources(user_id: int, channel_ids: list[int]) -> Sources:
    """일정 메뉴: 내 일정과, 읽을 수 있는 할 일 채널에서 내가 책임자·담당자인 할 일."""
    assigned = select(TaskAssignee.post_id).where(TaskAssignee.user_id == user_id)
    tasks = (
        select(Task, Post)
        .join(Post, Post.id == Task.post_id)
        .where(
            Post.channel_id.in_(channel_ids),
            Post.deleted_at.is_(None),
            or_(Task.owner_id == user_id, Task.post_id.in_(assigned)),
        )
    )
    return Sources(tasks, my_events(user_id))


async def day_items(
    session: AsyncSession, sources: Sources, first: date, last: date
) -> dict[date, list[DayItem]]:
    """first부터 last까지 날짜마다 일정과 할 일. 취소한 것은 뺀다."""
    found: dict[date, list[DayItem]] = defaultdict(list)
    start, end = local(first), local(last + timedelta(days=1))
    events = (
        []
        if sources.events is None
        else (
            await session.execute(
                sources.events.where(
                    ScheduleEvent.starts_at < end,
                    ScheduleEvent.ends_at > start,
                    ScheduleEvent.canceled_at.is_(None),
                ).order_by(ScheduleEvent.all_day.desc(), ScheduleEvent.starts_at)
            )
        ).all()
    )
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
    current = today()
    begin_at, end_at = local(first), local(last + timedelta(days=1))
    shows_today = first <= current <= last
    started = or_(Task.status.in_(("doing", "review")), Task.start_date <= current)
    tasks = (
        await session.execute(
            sources.tasks.where(
                Task.status != "canceled",
                or_(
                    Task.start_date.between(first, last),
                    Task.due_date.between(first, last),
                    and_(
                        Task.status == "done",
                        Task.completed_at >= begin_at,
                        Task.completed_at < end_at,
                    ),
                    and_(Task.status.in_(("todo", "doing", "review")), started)
                    if shows_today
                    else False,
                ),
            ).order_by(Task.due_time.nulls_last(), Task.post_id)
        )
    ).all()
    for task, post in tasks:
        for day, item in task_marks(task, post, current):
            if first <= day <= last:
                found[day].append(item)
    for day, items in found.items():
        # 일정이 먼저, 할 일은 종료·기한 지남·마감·시작·진행 순이다. 같은 할 일은 하루에 한 줄이다.
        seen: dict[int, DayItem] = {}
        events = [item for item in items if item.kind == "event"]
        for item in items:
            if item.kind != "task":
                continue
            kept = seen.get(item.post_id)
            if kept is None or PHASE_ORDER[item.phase] < PHASE_ORDER[kept.phase]:
                seen[item.post_id] = item
        found[day] = events + sorted(seen.values(), key=lambda one: PHASE_ORDER[one.phase])
    return found


def task_marks(task: Task, post: Post, current: date) -> list[tuple[date, DayItem]]:
    """할 일이 달력에 놓이는 날과 단계.

    시작일(시작), 끝나지 않았으면 오늘(진행), 기한(마감·기한 지남), 완료한 날(종료).
    """
    title = post.title or ""
    # 상태 이름 "할 일"은 단계 옆에서 헷갈리므로 "시작 전"으로 쓴다.
    status = "시작 전" if task.status == "todo" else STATUS_LABELS[task.status]

    def mark(day: date, phase: str, extra: str = "") -> tuple[date, DayItem]:
        label = PHASE_LABELS[phase] + (f" {extra}" if extra else "")
        return day, DayItem(
            "task", task.post_id, title, f"{label} · {status}", done=phase == "done", phase=phase
        )

    marks = []
    if task.start_date is not None:
        marks.append(mark(task.start_date, "start"))
    if task.status == "done":
        if task.completed_at is not None:
            marks.append(mark(task.completed_at.astimezone(LOCAL_TZ).date(), "done"))
        return marks
    if task.due_date is not None:
        hour = f"{task.due_time:%H:%M}" if task.due_time else ""
        marks.append(mark(task.due_date, "overdue" if is_overdue(task) else "due", hour))
    started = task.status in ("doing", "review") or (
        task.start_date is not None and task.start_date <= current
    )
    if started:
        marks.append(mark(current, "progress"))
    return marks


async def calendar(
    session: AsyncSession,
    sources: Sources,
    month: date,
    week_of: date | None = None,
    mode: str = "month",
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
        sources,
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
    return Calendar(month, weeks, week, week_start, "week" if mode == "week" else "month")


async def one_day(session: AsyncSession, sources: Sources, day: date) -> Day:
    items = await day_items(session, sources, day, day)
    return Day(day, True, day == today(), items.get(day, []))
