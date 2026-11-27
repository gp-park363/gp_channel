"""할 일·일정 채널 1단계: 할 일 올리기, 책임자·담당자, 상태, 변경 기록, 목록."""

from datetime import UTC, date, datetime, time

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import AuditLog, Task, TaskAssignee, TaskChange
from app.services.delivery import messages_for
from app.services.realtime import Event
from app.services.tasks import is_overdue
from tests.conftest import FULL, add_channel, add_group, add_user, browser, grant, run

READ_ONLY = {"read": "allow", "reply_read": "allow", "reply_write": "allow"}


def fetch(query) -> list:
    async def load() -> list:
        async with SessionLocal() as session:
            return list(await session.scalars(query))

    return run(load())


def setup_channel():
    """책임자(lead), 담당자 둘(kim, lee), 읽기만 있는 사람(viewer), 권한 없는 사람(outsider)."""
    manager = add_user("관리자")
    lead = add_user("팀장")
    kim = add_user("김담당")
    lee = add_user("이담당")
    viewer = add_user("열람자")
    outsider = add_user("외부인")
    group = add_group(manager)
    channel = add_channel(group, "마케팅 할 일", type="task")
    for person in (lead, kim, lee):
        grant(channel, person, **FULL)
    grant(channel, viewer, **READ_ONLY)
    return channel, manager, lead, kim, lee, viewer, outsider


def create(page, channel, title="보도자료 초안", owner=None, assignees=(), **extra):
    data = {"title": title, "body": extra.pop("body", "본문"), **extra}
    if owner is not None:
        data["owner"] = [str(owner.id)]
    data["assignees"] = [str(person.id) for person in assignees]
    return page.post(f"/channels/{channel.id}/tasks", data=data)


def created_id(response) -> int:
    assert response.status_code == 200, response.text
    return int(response.headers["HX-Redirect"].rsplit("/", 1)[1])


def act(page, post_id, action, expected, note=""):
    return page.post(
        f"/tasks/{post_id}/status", data={"action": action, "from": expected, "note": note}
    )


def status_of(post_id) -> str:
    return fetch(select(Task.status).where(Task.post_id == post_id))[0]


def test_task_channel_type_is_available_to_create():
    manager = add_user("관리자")
    group = add_group(manager)
    page = browser(manager)
    response = page.post(f"/groups/{group.id}/channels", data={"name": "할 일", "type": "task"})
    assert response.status_code == 200, response.text
    assert "할 일·일정" in page.get(f"/groups/{group.id}/settings").text


def test_create_task_with_owner_and_assignees():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    assert "새 할 일" in page.get(f"/channels/{channel.id}/tasks/new").text
    post_id = created_id(
        create(page, channel, owner=lead, assignees=[kim, lee], due_date="2026-12-10")
    )
    task = fetch(select(Task).where(Task.post_id == post_id))[0]
    assert (task.owner_id, task.status, task.due_date, task.depth) == (
        lead.id,
        "todo",
        date(2026, 12, 10),
        1,
    )
    assignees = fetch(select(TaskAssignee.user_id).where(TaskAssignee.post_id == post_id))
    assert set(assignees) == {kim.id, lee.id}
    shown = page.get(f"/tasks/{post_id}").text
    assert "보도자료 초안" in shown and "김담당, 이담당" in shown and "12-10(목)" in shown
    listing = page.get(f"/channels/{channel.id}").text
    assert f'href="/tasks/{post_id}"' in listing and "책임 팀장" in listing
    assert page.get(f"/posts/{post_id}").headers["location"] == f"/tasks/{post_id}"
    assert fetch(select(AuditLog.action).where(AuditLog.target_id == post_id)) == ["task.create"]


def test_create_requires_owner_assignees_and_readers():
    channel, _, lead, kim, _, viewer, outsider = setup_channel()
    page = browser(lead)
    assert create(page, channel, owner=lead, assignees=[]).status_code == 400
    assert create(page, channel, assignees=[kim]).status_code == 400
    assert create(page, channel, title=" ", owner=lead, assignees=[kim]).status_code == 400
    refused = create(page, channel, owner=lead, assignees=[outsider])
    assert refused.status_code == 400 and "외부인" in refused.json()["detail"]
    assert create(page, channel, owner=outsider, assignees=[kim]).status_code == 400
    # 읽기만 있어도 담당자는 될 수 있다. 올리려면 쓰기 권한이 있어야 한다.
    assert create(page, channel, owner=lead, assignees=[viewer]).status_code == 200
    assert create(browser(viewer), channel, owner=viewer, assignees=[viewer]).status_code == 403
    many = [add_user(f"사람{number}") for number in range(21)]
    for person in many:
        grant(channel, person, **READ_ONLY)
    assert create(page, channel, owner=lead, assignees=many).status_code == 400
    assert create(page, channel, owner=lead, assignees=[kim], due_time="10:00").status_code == 400


def test_assignee_requests_and_owner_completes():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim, lee]))
    worker, owner = browser(kim), browser(lead)

    assert act(worker, post_id, "complete", "todo").status_code == 403
    assert act(worker, post_id, "start", "todo").status_code == 200
    assert act(worker, post_id, "request", "doing", "초안 올렸습니다").status_code == 200
    assert status_of(post_id) == "review"
    assert "완료를 요청했습니다" in owner.get(f"/tasks/{post_id}").text

    assert act(owner, post_id, "return", "review").status_code == 400
    assert act(owner, post_id, "return", "review", "표를 고쳐 주세요").status_code == 200
    assert status_of(post_id) == "doing"
    assert act(browser(lee), post_id, "request", "doing").status_code == 200
    assert act(worker, post_id, "complete", "review").status_code == 403
    assert act(owner, post_id, "complete", "review").status_code == 200
    task = fetch(select(Task).where(Task.post_id == post_id))[0]
    assert (task.status, task.completed_by, task.requested_by) == ("done", lead.id, lee.id)

    assert act(worker, post_id, "reopen", "done").status_code == 403
    assert act(owner, post_id, "reopen", "done").status_code == 200
    task = fetch(select(Task).where(Task.post_id == post_id))[0]
    assert (task.status, task.completed_at, task.requested_by) == ("doing", None, None)

    thread = owner.get(f"/posts/{post_id}/thread").text
    assert "김담당님이 상태를 진행 중에서 완료 요청(으)로 바꿨습니다" in thread
    assert "표를 고쳐 주세요" in thread and "초안 올렸습니다" in thread
    actions = fetch(select(AuditLog.action).where(AuditLog.target_id == post_id))
    assert actions.count("task.request") == 2 and "task.return" in actions


def test_owner_who_is_assignee_completes_without_request():
    channel, _, lead, _, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, owner=lead, assignees=[lead]))
    assert act(page, post_id, "request", "todo").status_code == 403
    assert act(page, post_id, "complete", "todo").status_code == 200
    assert status_of(post_id) == "done"


def test_stale_status_change_is_refused():
    channel, _, lead, kim, _, _, _ = setup_channel()
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    assert act(browser(lead), post_id, "complete", "todo").status_code == 200
    # 담당자의 화면은 아직 할 일이다.
    assert act(browser(kim), post_id, "start", "todo").status_code == 409


def test_cancel_and_restore_by_owner_or_group_manager():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    grant(channel, manager, **READ_ONLY)
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    assert act(browser(kim), post_id, "cancel", "todo").status_code == 403
    assert act(browser(manager), post_id, "cancel", "todo").status_code == 200
    assert "취소 1" in browser(lead).get(f"/channels/{channel.id}/tasks?tab=canceled").text
    assert act(browser(lead), post_id, "restore", "canceled").status_code == 200
    assert status_of(post_id) == "todo"


def test_only_owner_changes_assignees_and_never_to_zero():
    channel, _, lead, kim, lee, viewer, outsider = setup_channel()
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    url = f"/tasks/{post_id}/assignees"
    assert browser(kim).post(url, data={"people": [str(lee.id)]}).status_code == 403
    owner = browser(lead)
    assert owner.post(url, data={}).status_code == 400
    assert owner.post(url, data={"people": [str(outsider.id)]}).status_code == 400
    assert owner.post(url, data={"people": [str(lee.id), str(viewer.id)]}).status_code == 200
    assignees = fetch(select(TaskAssignee.user_id).where(TaskAssignee.post_id == post_id))
    assert set(assignees) == {lee.id, viewer.id}
    # 빠진 담당자는 더 이상 상태를 바꾸지 못한다.
    assert act(browser(kim), post_id, "start", "todo").status_code == 403
    thread = owner.get(f"/posts/{post_id}/thread").text
    assert "팀장님이 담당자를 김담당에서 이담당, 열람자(으)로 바꿨습니다" in thread


def test_owner_hands_over_and_manager_can_reassign():
    channel, manager, lead, kim, lee, _, outsider = setup_channel()
    # 제목과 사람만 보이는 관리 화면은 내 할 일 단계에서 만든다. 지금은 채널을 읽는 관리자다.
    grant(channel, manager, **READ_ONLY)
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    url = f"/tasks/{post_id}/owner"
    assert browser(kim).post(url, data={"owner": [str(kim.id)]}).status_code == 403
    assert browser(lead).post(url, data={"owner": [str(outsider.id)]}).status_code == 400
    assert browser(lead).post(url, data={"owner": [str(lee.id)]}).status_code == 200
    # 넘긴 사람은 이제 책임자가 아니다.
    assert act(browser(lead), post_id, "complete", "todo").status_code == 403
    assert browser(manager).post(url, data={"owner": [str(kim.id)]}).status_code == 200
    assert fetch(select(Task.owner_id).where(Task.post_id == post_id)) == [kim.id]
    fields = fetch(select(TaskChange.field).where(TaskChange.post_id == post_id))
    assert fields == ["owner", "owner"]


def test_edit_title_body_and_due():
    channel, _, lead, kim, _, _, _ = setup_channel()
    # 김담당이 올리고 팀장을 책임자로 둔다.
    post_id = created_id(
        create(browser(kim), channel, owner=lead, assignees=[kim], due_date="2026-12-01")
    )
    url = f"/tasks/{post_id}/edit"
    author = browser(kim)
    assert author.get(url).status_code == 200
    response = author.post(
        url, data={"title": "새 제목", "body": "새 본문", "due_date": "2027-01-01"}
    )
    assert response.status_code == 200
    task = fetch(select(Task).where(Task.post_id == post_id))[0]
    assert task.due_date == date(2026, 12, 1)  # 작성자는 기한을 못 바꾼다.
    owner = browser(lead)
    response = owner.post(
        url,
        data={"title": "새 제목", "body": "새 본문", "due_date": "2026-12-03", "due_time": "15:00"},
    )
    assert response.status_code == 200
    task = fetch(select(Task).where(Task.post_id == post_id))[0]
    assert (task.due_date, task.due_time) == (date(2026, 12, 3), time(15, 0))
    thread = owner.get(f"/posts/{post_id}/thread").text
    assert "제목을 보도자료 초안에서 새 제목(으)로" in thread
    assert "기한을 12-01(화)에서 12-03(목) 15:00(으)로" in thread
    assert browser(add_user("남")).get(url).status_code == 404


def test_tabs_filter_mine_and_owned():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    create(page, channel, title="김의 일", owner=lead, assignees=[kim])
    create(page, channel, title="이의 일", owner=kim, assignees=[lee])
    mine = browser(kim).get(f"/channels/{channel.id}/tasks?tab=mine").text
    assert "김의 일" in mine and "이의 일" not in mine
    owned = browser(kim).get(f"/channels/{channel.id}/tasks?tab=owned").text
    assert "이의 일" in owned and "김의 일" not in owned


def test_task_list_orders_by_due_date():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    create(page, channel, title="기한 없음", owner=lead, assignees=[kim])
    create(page, channel, title="나중", owner=lead, assignees=[kim], due_date="2026-12-20")
    create(page, channel, title="먼저", owner=lead, assignees=[kim], due_date="2026-12-02")
    text = page.get(f"/channels/{channel.id}/tasks").text
    assert text.index("먼저") < text.index("나중") < text.index("기한 없음")


def test_overdue_uses_local_time():
    task = Task(status="doing", due_date=date(2026, 12, 1))
    # 한국 시간 12-01 23:30은 아직 기한 안이다.
    assert not is_overdue(task, datetime(2026, 12, 1, 14, 30, tzinfo=UTC))
    assert is_overdue(task, datetime(2026, 12, 1, 15, 30, tzinfo=UTC))
    task.due_time = time(10, 0)
    assert is_overdue(task, datetime(2026, 12, 1, 1, 30, tzinfo=UTC))
    task.status = "done"
    assert not is_overdue(task, datetime(2027, 1, 1, tzinfo=UTC))


def test_list_receives_rows_over_sse():
    channel, _, lead, kim, _, _, outsider = setup_channel()
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    messages = run(messages_for(Event("created", channel.id, post_id, lead.id), kim.id))
    assert [name for name, _ in messages] == [f"ch-{channel.id}"]
    assert "보도자료 초안" in messages[0][1]
    messages = run(messages_for(Event("updated", channel.id, post_id, lead.id), kim.id))
    assert f"row-{post_id}" in [name for name, _ in messages]
    assert run(messages_for(Event("created", channel.id, post_id, lead.id), outsider.id)) is None


def test_reply_and_delete_follow_common_rules():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, owner=lead, assignees=[kim]))
    assert browser(kim).post(f"/posts/{post_id}/replies", data={"body": "확인"}).status_code == 200
    # 답글이 있으면 지울 수 없다(F-18).
    assert page.post(f"/posts/{post_id}/delete").status_code == 409
    assert page.get(f"/posts/{post_id}/edit").status_code == 403
