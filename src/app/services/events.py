"""할 일·일정 채널의 일정(task_channel.md 8절). 시작·종료, 장소, 참석자, 참석 응답을 다룬다.

일정에는 책임자·담당자가 없다. 작성자가 고치고 취소하며, 지나간 일정은 고칠 수 없다.
"""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.templating import LOCAL_TZ
from app.models import EVENT_RESPONSES, Channel, EventAttendee, Post, ScheduleEvent, User
from app.services import notify
from app.services.audit import record_audit
from app.services.permissions import ChannelAccess
from app.services.tasks import (
    WEEKDAYS,
    TaskError,
    add_change,
    clean_title,
    eligible,
    names,
    now,
    people_text,
)

MAX_LOCATION = 100
MAX_ATTENDEES = 100
MAX_DAYS = 31
UPCOMING = 5


@dataclass
class EventDoc:
    post: Post
    channel: Channel
    event: ScheduleEvent
    attendees: dict[int, str | None] = field(default_factory=dict)

    @property
    def is_over(self) -> bool:
        return self.event.ends_at <= now()

    @property
    def is_canceled(self) -> bool:
        return self.event.canceled_at is not None

    def may_edit(self, user_id: int) -> bool:
        return self.post.author_id == user_id and not self.is_over and not self.is_canceled

    def may_respond(self, user_id: int) -> bool:
        return user_id in self.attendees and not self.is_over and not self.is_canceled


async def load_event(
    session: AsyncSession, post: Post, channel: Channel, *, lock: bool = False
) -> EventDoc | None:
    event = await session.get(ScheduleEvent, post.id, with_for_update=lock or None)
    if event is None:
        return None
    rows = await session.execute(
        select(EventAttendee.user_id, EventAttendee.response).where(
            EventAttendee.post_id == post.id
        )
    )
    return EventDoc(post, channel, event, dict(rows.all()))


def local(day: date, hour: time = time.min) -> datetime:
    return datetime.combine(day, hour, tzinfo=LOCAL_TZ)


def parse_period(
    start_date: str, start_time: str, end_date: str, end_time: str, all_day: bool
) -> tuple[datetime, datetime]:
    """한국 시간으로 받은 값을 시작·끝 시각으로 바꾼다. 종일이면 시각을 쓰지 않는다."""
    try:
        first = date.fromisoformat(start_date.strip())
        last = date.fromisoformat(end_date.strip()) if end_date.strip() else first
        if all_day:
            starts, ends = local(first), local(last + timedelta(days=1))
        else:
            if not start_time.strip():
                raise TaskError("시작 시각을 입력해 주세요. 하루 종일이면 종일을 고릅니다.")
            begin = time.fromisoformat(start_time.strip())
            finish = time.fromisoformat(end_time.strip()) if end_time.strip() else None
            starts = local(first, begin)
            ends = local(last, finish) if finish else starts + timedelta(hours=1)
    except ValueError as error:
        raise TaskError("일시 형식이 맞지 않습니다.") from error
    if not date(2000, 1, 1) <= first <= date(2100, 12, 31):
        raise TaskError("일정 날짜가 맞지 않습니다.")
    if ends <= starts:
        raise TaskError("끝나는 때는 시작보다 늦어야 합니다.")
    if ends - starts > timedelta(days=MAX_DAYS):
        raise TaskError(f"일정은 {MAX_DAYS}일까지 잡을 수 있습니다.")
    return starts, ends


def clean_location(location: str) -> str | None:
    location = " ".join(location.split())
    if len(location) > MAX_LOCATION:
        raise TaskError(f"장소는 {MAX_LOCATION}자까지입니다.")
    return location or None


def period_text(event: ScheduleEvent) -> str:
    """예: 12-01(화) 10:00–11:00, 12-01(화) 종일, 12-01(화)~12-03(목)"""
    starts = event.starts_at.astimezone(LOCAL_TZ)
    ends = event.ends_at.astimezone(LOCAL_TZ)

    def day(value: datetime | date) -> str:
        return f"{value:%m-%d}({WEEKDAYS[value.weekday()]})"

    if event.all_day:
        last = (ends - timedelta(days=1)).date()
        if last == starts.date():
            return f"{day(starts)} 종일"
        return f"{day(starts)}~{day(last)}"
    if starts.date() == ends.date():
        return f"{day(starts)} {starts:%H:%M}–{ends:%H:%M}"
    return f"{day(starts)} {starts:%H:%M} ~ {day(ends)} {ends:%H:%M}"


def form_values(event: ScheduleEvent) -> dict[str, str]:
    """고치기 화면의 입력 값. 종일 일정의 끝 날짜는 마지막 날로 보여준다."""
    starts = event.starts_at.astimezone(LOCAL_TZ)
    ends = event.ends_at.astimezone(LOCAL_TZ)
    if event.all_day:
        ends -= timedelta(days=1)
        return {"start_date": f"{starts:%Y-%m-%d}", "end_date": f"{ends:%Y-%m-%d}"}
    return {
        "start_date": f"{starts:%Y-%m-%d}",
        "start_time": f"{starts:%H:%M}",
        "end_date": f"{ends:%Y-%m-%d}",
        "end_time": f"{ends:%H:%M}",
    }


async def check_attendees(
    session: AsyncSession, channel: Channel, user_ids: Sequence[int]
) -> list[int]:
    picked = list(dict.fromkeys(user_ids))
    if len(picked) > MAX_ATTENDEES:
        raise TaskError(f"참석자는 {MAX_ATTENDEES}명까지입니다.")
    allowed = await eligible(session, channel, picked)
    if missing := [user_id for user_id in picked if user_id not in allowed]:
        found = await names(session, missing)
        raise TaskError(
            "참석자는 이 채널을 읽을 수 있는 사람이어야 합니다: "
            + ", ".join(found.get(user_id, str(user_id)) for user_id in missing)
        )
    return picked


async def create_event(
    session: AsyncSession,
    channel: Channel,
    author: User,
    *,
    title: str,
    body: str,
    period: tuple[str, str, str, str, bool],
    location: str,
    attendees: Sequence[int],
) -> EventDoc:
    title = clean_title(title)
    starts, ends = parse_period(*period)
    place = clean_location(location)
    picked = await check_attendees(session, channel, attendees)
    post = Post(channel_id=channel.id, author_id=author.id, body_md=body, title=title)
    session.add(post)
    await session.flush()
    event = ScheduleEvent(
        post_id=post.id, starts_at=starts, ends_at=ends, all_day=period[4], location=place
    )
    session.add(event)
    await session.flush()
    session.add_all(EventAttendee(post_id=post.id, user_id=user_id) for user_id in picked)
    record_audit(
        session,
        actor_id=author.id,
        action="event.create",
        target_type="post",
        target_id=post.id,
        starts_at=starts.isoformat(),
        ends_at=ends.isoformat(),
        user_ids=picked,
    )
    await notify.enqueue(session, "event_invited", post.id, picked, author.id)
    return EventDoc(post, channel, event, dict.fromkeys(picked))


async def edit_event(
    session: AsyncSession,
    doc: EventDoc,
    actor: User,
    *,
    title: str,
    body: str,
    period: tuple[str, str, str, str, bool],
    location: str,
    attendees: Sequence[int],
) -> tuple[bool, set[int]]:
    """본문이 바뀌었는지와, 일시·장소가 바뀌어 알려야 할 참석자를 돌려준다.

    참석자의 응답은 일시·장소를 바꿔도 그대로 둔다(8절).
    """
    if doc.post.author_id != actor.id:
        raise TaskError("일정은 작성자만 고칠 수 있습니다.", forbidden=True)
    if doc.is_canceled or doc.is_over:
        raise TaskError("취소했거나 지나간 일정은 고칠 수 없습니다.", stale=True)
    title = clean_title(title)
    starts, ends = parse_period(*period)
    place = clean_location(location)
    picked = await check_attendees(session, doc.channel, attendees)
    event, post = doc.event, doc.post
    changed: set[int] = set()
    before_text = period_text(event)
    if (starts, ends, period[4]) != (event.starts_at, event.ends_at, event.all_day):
        event.starts_at, event.ends_at, event.all_day = starts, ends, period[4]
        add_change(session, post.id, actor.id, "period", before_text, period_text(event))
        changed |= set(picked)
    if place != event.location:
        add_change(session, post.id, actor.id, "location", event.location, place)
        event.location = place
        changed |= set(picked)
    before_people = list(doc.attendees)
    added = [user_id for user_id in picked if user_id not in doc.attendees]
    if set(picked) != set(before_people):
        for row in await session.scalars(
            select(EventAttendee).where(EventAttendee.post_id == post.id)
        ):
            if row.user_id not in picked:
                await session.delete(row)
        session.add_all(
            EventAttendee(post_id=post.id, user_id=user_id)
            for user_id in picked
            if user_id not in doc.attendees
        )
        add_change(
            session,
            post.id,
            actor.id,
            "attendees",
            await people_text(session, before_people),
            await people_text(session, picked),
        )
        doc.attendees = {user_id: doc.attendees.get(user_id) for user_id in picked}
    record_audit(
        session,
        actor_id=actor.id,
        action="event.edit",
        target_type="post",
        target_id=post.id,
        starts_at=starts.isoformat(),
        ends_at=ends.isoformat(),
        location=place,
        user_ids=picked,
    )
    if title != post.title:
        add_change(session, post.id, actor.id, "title", post.title, title)
    body_changed = title != post.title or body != post.body_md
    if body_changed:
        post.title, post.body_md, post.edited_at = title, body, now()
    await notify.enqueue(session, "event_invited", post.id, added, actor.id)
    await notify.enqueue(session, "event_changed", post.id, changed - set(added), actor.id)
    return body_changed, changed - {actor.id}


async def cancel_event(session: AsyncSession, doc: EventDoc, actor: User) -> None:
    if doc.post.author_id != actor.id:
        raise TaskError("일정은 작성자만 취소할 수 있습니다.", forbidden=True)
    if doc.is_canceled or doc.is_over:
        raise TaskError("이미 취소했거나 지나간 일정입니다.", stale=True)
    doc.event.canceled_at, doc.event.canceled_by = now(), actor.id
    add_change(session, doc.post.id, actor.id, "event_cancel", None, None)
    record_audit(
        session, actor_id=actor.id, action="event.cancel", target_type="post", target_id=doc.post.id
    )
    await notify.enqueue(session, "event_canceled", doc.post.id, list(doc.attendees), actor.id)


async def respond(session: AsyncSession, doc: EventDoc, user: User, answer: str) -> None:
    if answer not in EVENT_RESPONSES:
        raise TaskError("참석, 불참, 미정 중에서 골라 주세요.")
    if user.id not in doc.attendees:
        raise TaskError("참석자만 응답할 수 있습니다.", forbidden=True)
    if doc.is_canceled or doc.is_over:
        raise TaskError("취소했거나 지나간 일정에는 응답할 수 없습니다.", stale=True)
    row = await session.get(EventAttendee, (doc.post.id, user.id))
    row.response, row.responded_at = answer, now()
    doc.attendees[user.id] = answer


# 보기


@dataclass
class EventRow:
    post_id: int
    title: str
    period: str
    location: str | None
    canceled: bool
    over: bool
    counts: dict[str, int]
    mine: str | None
    invited: bool
    reply_count: int

    @property
    def summary(self) -> str:
        parts = [
            f"{EVENT_RESPONSES[key]} {self.counts[key]}"
            for key in EVENT_RESPONSES
            if self.counts.get(key)
        ]
        if self.counts.get("none"):
            parts.append(f"응답 전 {self.counts['none']}")
        return " · ".join(parts)


async def build_event_rows(
    session: AsyncSession, pairs: Sequence[tuple[ScheduleEvent, Post]], user_id: int
) -> list[EventRow]:
    ids = [event.post_id for event, _ in pairs]
    counts: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    mine: dict[int, str | None] = {}
    for post_id, attendee, answer in await session.execute(
        select(EventAttendee.post_id, EventAttendee.user_id, EventAttendee.response).where(
            EventAttendee.post_id.in_(ids)
        )
    ):
        counts[post_id][answer or "none"] += 1
        if attendee == user_id:
            mine[post_id] = answer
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
        EventRow(
            post_id=event.post_id,
            title=post.title or "",
            period=period_text(event),
            location=event.location,
            canceled=event.canceled_at is not None,
            over=event.ends_at <= at,
            counts=dict(counts[event.post_id]),
            mine=mine.get(event.post_id),
            invited=event.post_id in mine,
            reply_count=replies.get(event.post_id, 0),
        )
        for event, post in pairs
    ]


def visible_events(channel: Channel, access: ChannelAccess, user_id: int):
    query = (
        select(ScheduleEvent, Post)
        .join(Post, Post.id == ScheduleEvent.post_id)
        .where(Post.channel_id == channel.id, Post.deleted_at.is_(None))
    )
    if not access.read:
        query = query.where(Post.author_id == user_id)
    return query


async def event_counts(
    session: AsyncSession, channel: Channel, access: ChannelAccess, user_id: int
) -> tuple[int, int]:
    """다가오는(진행 중 포함) 일정 수와 지난 일정 수."""
    at = now()
    base = visible_events(channel, access, user_id).subquery()
    upcoming = await session.scalar(
        select(func.count()).select_from(base).where(base.c.ends_at > at)
    )
    past = await session.scalar(select(func.count()).select_from(base).where(base.c.ends_at <= at))
    return upcoming or 0, past or 0


async def event_list(
    session: AsyncSession,
    channel: Channel,
    access: ChannelAccess,
    user_id: int,
    *,
    past: bool,
    offset: int = 0,
    limit: int = 50,
    live_only: bool = False,
) -> list[EventRow]:
    """다가오는 일정은 가까운 순, 지난 일정은 최근 순. live_only면 취소한 일정을 뺀다."""
    at = now()
    query = visible_events(channel, access, user_id)
    if past:
        query = query.where(ScheduleEvent.ends_at <= at).order_by(ScheduleEvent.starts_at.desc())
    else:
        query = query.where(ScheduleEvent.ends_at > at).order_by(ScheduleEvent.starts_at)
    if live_only:
        query = query.where(ScheduleEvent.canceled_at.is_(None))
    pairs = (await session.execute(query.offset(offset).limit(limit))).all()
    return await build_event_rows(session, pairs, user_id)


async def event_row(session: AsyncSession, post: Post, user_id: int) -> EventRow | None:
    event = await session.get(ScheduleEvent, post.id)
    if event is None:
        return None
    (row,) = await build_event_rows(session, [(event, post)], user_id)
    return row


async def attendee_rows(session: AsyncSession, doc: EventDoc) -> list[tuple[str, str]]:
    """참석자 이름과 응답. 일정을 볼 수 있는 사람 모두에게 보인다."""
    found = await names(session, doc.attendees)
    rows = [
        (found.get(user_id, ""), EVENT_RESPONSES.get(answer or "", "응답 전"))
        for user_id, answer in doc.attendees.items()
    ]
    order = {**{label: index for index, label in enumerate(EVENT_RESPONSES.values())}, "응답 전": 9}
    return sorted(rows, key=lambda row: (order[row[1]], row[0]))
