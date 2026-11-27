"""할 일·일정 채널 6단계: 내 할 일, 알림, 모아 보기, @소속, 책임자 없는 할 일."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from app.core.db import SessionLocal
from app.models import PermissionGrant, PushOutbox, Task, TaskDigestRun, User
from app.services import push
from app.services.delivery import todo_count
from app.services.task_inbox import run_digest
from tests.conftest import add_department, add_user, browser, join, run
from tests.test_alerts import deliver, device_of, execute, opened, queued, service  # noqa: F401
from tests.test_tasks import (
    act,
    create,
    created_id,
    make_event,
    setup_channel,
    status_of,
    sub,
)


@pytest.fixture(autouse=True)
def vapid(monkeypatch):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "vapid_private_key", push.generate_private_key())
    monkeypatch.setattr(settings, "vapid_subject", "mailto:push@example.com")
    return settings


def kinds(user) -> list[str]:
    return [kind for kind, user_id, _ in queued() if user_id == user.id]


def clear_outbox() -> None:
    execute(delete(PushOutbox))


# 그때그때 보내는 알림


def test_assignment_owner_and_review_alerts():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    post_id = created_id(create(browser(kim), channel, owner=lead, assignees=[kim, lee]))
    # 올린 본인(김담당)에게는 보내지 않는다.
    assert kinds(lee) == ["task_assigned"] and kinds(lead) == ["task_owner"] and kinds(kim) == []
    clear_outbox()
    assert act(browser(lee), post_id, "request", "todo").status_code == 200
    assert kinds(lead) == ["task_review"]
    assert act(browser(lead), post_id, "return", "review", "다시").status_code == 200
    assert sorted(kinds(kim) + kinds(lee)) == ["task_returned", "task_returned"]
    clear_outbox()
    assert act(browser(lead), post_id, "complete", "doing").status_code == 200
    assert kinds(kim) == ["task_done"]


def test_task_alert_is_dropped_when_no_longer_pending(service):  # noqa: F811
    channel, _, lead, kim, lee, _, _ = setup_channel()
    device = device_of(lee, "https://fcm.googleapis.com/fcm/send/lee")
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[lee]))
    # 보내기 전에 담당자에서 빠지면 보내지 않는다.
    browser(lead).post(f"/tasks/{post_id}/assignees", data={"people": [str(kim.id)]})
    deliver()
    assert ("task_assigned", lee.id, "done") in queued()
    assert opened(device, service) == []


def test_task_alert_payload_has_only_kind_and_channel(service):  # noqa: F811
    channel, _, lead, kim, _, _, _ = setup_channel()
    device = device_of(kim, "https://fcm.googleapis.com/fcm/send/kim")
    post_id = created_id(
        create(browser(lead), channel, title="비밀 제목", owner=lead, assignees=[kim])
    )
    deliver()
    (payload,) = opened(device, service)
    assert payload["title"] == "할 일을 맡게 되었습니다"
    assert payload["body"] == "마케팅 할 일" and payload["url"] == f"/tasks/{post_id}"
    assert "비밀" not in str(payload)


def test_event_invite_change_and_cancel_alerts():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(make_event(page, channel, attendees=[kim]))
    assert kinds(kim) == ["event_invited"]
    clear_outbox()
    page.post(
        f"/events/{post_id}/edit",
        data={
            "title": "주간 회의",
            "start_date": "2030-12-02",
            "start_time": "15:00",
            "end_time": "16:00",
            "attendees": [str(kim.id), str(lee.id)],
        },
    )
    assert kinds(kim) == ["event_changed"] and kinds(lee) == ["event_invited"]
    clear_outbox()
    page.post(f"/events/{post_id}/cancel")
    assert sorted(kinds(kim) + kinds(lee)) == ["event_canceled", "event_canceled"]


# 내 할 일


def test_todo_page_and_count():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    today = datetime.now(UTC).astimezone().date().isoformat()
    page = browser(lead)
    due_today = created_id(
        create(page, channel, title="오늘 할 일", owner=lead, assignees=[kim], due_date=today)
    )
    create(page, channel, title="먼 할 일", owner=lead, assignees=[kim], due_date="2030-01-01")
    created_id(
        create(
            page, channel, title="지난 할 일", owner=lead, assignees=[lee], due_date="2020-01-01"
        )
    )
    text = browser(kim).get("/todo").text
    assert "맡은 할 일" in text and "오늘 할 일" in text and "먼 할 일" in text
    assert run(todo_count(kim.id)) == 1  # 오늘 것만 센다
    # 책임자에게는 기한 지난 할 일이 책임 할 일로 보인다.
    owner_text = page.get("/todo").text
    assert "책임 할 일" in owner_text and "지난 할 일" in owner_text
    assert run(todo_count(lead.id)) == 1
    assert act(browser(kim), due_today, "request", "todo").status_code == 200
    assert run(todo_count(kim.id)) == 0  # 완료 요청한 것은 세지 않는다
    assert run(todo_count(lead.id)) == 2  # 완료 요청이 책임 할 일로 온다
    assert "완료 요청함" in browser(kim).get("/todo").text


def test_todo_shows_upcoming_events_and_counts_unanswered_today():
    channel, _, lead, kim, _, _, _ = setup_channel()
    today = datetime.now(UTC).astimezone().date().isoformat()
    page = browser(lead)
    post_id = created_id(
        make_event(
            page,
            channel,
            title="오늘 회의",
            attendees=[kim],
            start_date=today,
            start_time="23:00",
            end_time="23:30",
        )
    )
    text = browser(kim).get("/todo").text
    assert "오늘·이번 주 일정" in text and "오늘 회의" in text and "응답 전" in text
    assert run(todo_count(kim.id)) == 1
    browser(kim).post(f"/events/{post_id}/response", data={"answer": "yes"})
    assert run(todo_count(kim.id)) == 0


def test_losing_channel_access_drops_from_todo():
    channel, _, lead, kim, _, _, _ = setup_channel()
    today = datetime.now(UTC).astimezone().date().isoformat()
    create(browser(lead), channel, title="오늘 할 일", owner=lead, assignees=[kim], due_date=today)
    assert run(todo_count(kim.id)) == 1
    execute(delete(PermissionGrant).where(PermissionGrant.subject_id == kim.id))
    assert run(todo_count(kim.id)) == 0


# 모아 보기


def at_local(hour: int, minute: int = 0, day: str = "2030-12-02") -> datetime:
    from app.core.templating import LOCAL_TZ

    return datetime.fromisoformat(f"{day}T{hour:02d}:{minute:02d}").replace(tzinfo=LOCAL_TZ)


def digest_rows() -> list[PushOutbox]:
    async def load():
        async with SessionLocal() as session:
            return list(
                await session.scalars(
                    select(PushOutbox)
                    .where(PushOutbox.kind == "task_digest")
                    .order_by(PushOutbox.id)
                )
            )

    return run(load())


def go_digest(at: datetime) -> int:
    async def go():
        async with SessionLocal() as session:
            return await run_digest(session, at)

    return run(go())


def test_digest_runs_once_per_slot_and_window():
    channel, _, lead, kim, _, _, _ = setup_channel()
    create(browser(lead), channel, owner=lead, assignees=[kim], due_date="2030-12-02")
    assert go_digest(at_local(7, 59)) == 0
    assert go_digest(at_local(8, 0)) == 2  # 책임자와 담당자
    assert go_digest(at_local(8, 30)) == 0  # 같은 회차는 한 번만
    assert go_digest(at_local(12, 0)) == 0  # 늦게 켜져도 3시간 안에서만
    assert go_digest(at_local(13, 5)) == 2
    keys = sorted(row.dedupe_key for row in digest_rows())
    assert keys[0].startswith("digest:2030-12-02:afternoon:")
    assert len(run(_runs())) == 2


async def _runs():
    async with SessionLocal() as session:
        return list(await session.scalars(select(TaskDigestRun)))


def test_digest_message_counts_and_skips_when_nothing_left(service, monkeypatch):  # noqa: F811
    from app.services import notify, task_inbox

    channel, _, lead, kim, _, _, _ = setup_channel()
    device = device_of(kim, "https://fcm.googleapis.com/fcm/send/kim")
    page = browser(lead)
    create(page, channel, title="지난", owner=lead, assignees=[kim], due_date="2030-12-01")
    create(page, channel, title="오늘", owner=lead, assignees=[kim], due_date="2030-12-02")
    create(page, channel, title="내일", owner=lead, assignees=[kim], due_date="2030-12-03")
    make_event(page, channel, title="오늘 회의", attendees=[kim], start_date="2030-12-02")
    clear_outbox()
    morning = at_local(8, 0)
    monkeypatch.setattr(notify, "datetime", _Frozen(morning))
    go_digest(morning)
    deliver()
    (payload,) = opened(device, service)
    assert payload["title"] == "오늘 챙길 할 일과 일정이 있습니다"
    assert payload["body"] == "기한 지남 1 · 오늘까지 1 · 오늘 일정 1"
    assert payload["url"] == "/todo" and "오늘 회의" not in str(payload)
    afternoon = at_local(13, 0)
    monkeypatch.setattr(notify, "datetime", _Frozen(afternoon))
    digest = run(_digest_for(kim.id, "afternoon", afternoon, task_inbox))
    assert digest.body == "오늘까지 1 · 내일까지 1"
    # 넣은 뒤 보내기 전에 다 끝냈으면 보내지 않는다.
    execute(delete(PushOutbox))
    go_digest(afternoon)
    execute(update(Task).values(status="done"))
    deliver()
    assert ("task_digest", kim.id, "done") in queued()


class _Frozen:
    """notify가 보내기 직전에 쓰는 지금 시각을 고정한다."""

    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self, tz=None):
        return self.value


async def _digest_for(user_id, slot, at, module):
    async with SessionLocal() as session:
        return await module.digest_for(session, await session.get(User, user_id), slot, at)


def test_digest_body_for_owner_counts_review():
    from app.services import task_inbox

    channel, _, lead, kim, _, _, _ = setup_channel()
    post_id = created_id(
        create(browser(lead), channel, owner=lead, assignees=[kim], due_date="2030-12-02")
    )
    act(browser(kim), post_id, "request", "todo")
    morning = at_local(8, 0)
    owner = run(_digest_for(lead.id, "morning", morning, task_inbox))
    worker = run(_digest_for(kim.id, "morning", morning, task_inbox))
    # 완료 요청한 담당자는 빠지고, 완료할 책임자는 센다.
    assert owner.today == 1 and worker.empty


# @소속


def test_department_pick_expands_to_readable_members():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    team = add_department("영업팀")
    part = add_department("영업1파트", team)
    outsider = add_user("영업 신입")
    for person, department in ((kim, team), (lee, part), (outsider, team)):
        join(person, department)
    page = browser(lead)
    found = page.get(f"/channels/{channel.id}/task-people?q=영업&groups=true").json()
    assert {"id": f"d{team.id}", "name": "@영업팀"}.items() <= next(
        row for row in found if row["id"] == f"d{team.id}"
    ).items()
    assert not [
        row
        for row in page.get(f"/channels/{channel.id}/task-people?q=영업").json()
        if str(row["id"]).startswith("d")
    ]
    response = page.post(
        f"/channels/{channel.id}/tasks",
        data={"title": "영업 자료", "owner": [str(lead.id)], "assignees": [f"d{team.id}"]},
    )
    post_id = created_id(response)
    from app.models import TaskAssignee

    async def people():
        async with SessionLocal() as session:
            return set(
                await session.scalars(
                    select(TaskAssignee.user_id).where(TaskAssignee.post_id == post_id)
                )
            )

    # 하위 소속까지 펼치고, 채널을 읽을 수 없는 신입은 뺀다.
    assert run(people()) == {kim.id, lee.id}
    assert (
        page.post(
            f"/channels/{channel.id}/tasks",
            data={"title": "x", "owner": [str(lead.id)], "assignees": ["dx"]},
        ).status_code
        == 400
    )


# 책임자가 없는 할 일


def test_manager_reassigns_orphaned_task_without_reading_it():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    post_id = created_id(
        create(browser(lead), channel, title="남은 일", owner=lead, assignees=[kim])
    )
    execute(update(User).where(User.id == lead.id).values(status="inactive"))
    settings = browser(manager).get(f"/channels/{channel.id}/settings").text
    assert "책임자가 없는 할 일" in settings and "남은 일" in settings and "비활성" in settings
    assert "책임자가 없는 할 일" in browser(manager).get("/todo").text
    assert run(todo_count(manager.id)) == 1
    # 관리자는 채널 읽기 권한이 없어도 정한다. 다른 사람은 못 한다.
    url = f"/tasks/{post_id}/manager-owner"
    assert browser(kim).post(url, data={"owner": [str(kim.id)]}).status_code == 403
    assert browser(manager).post(url, data={"owner": [str(kim.id)]}).status_code == 200
    assert run(_owner(post_id)) == kim.id
    assert run(todo_count(manager.id)) == 0
    assert status_of(post_id) == "todo"


async def _owner(post_id):
    async with SessionLocal() as session:
        return (await session.get(Task, post_id)).owner_id


def test_subtask_and_read_only_assignee_alerts():
    channel, _, lead, kim, _, viewer, _ = setup_channel()
    top = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    clear_outbox()
    sub(browser(kim), top, "하위", kim, [viewer])
    assert kinds(viewer) == ["task_assigned"] and kinds(kim) == []
