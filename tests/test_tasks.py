"""할 일·일정 채널 1단계: 할 일 올리기, 책임자·담당자, 상태, 변경 기록, 목록."""

import io
import json
from datetime import UTC, date, datetime, time
from types import SimpleNamespace

from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.models import AppState, Attachment, AuditLog, Post, Task, TaskAssignee, TaskChange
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

    # 바꾼 기록은 상세의 기록 탭에 있고, 쓰레드에는 없다.
    log = owner.get(f"/tasks/{post_id}").text.split('data-panel="log"')[1]
    assert "김담당님이 상태를 진행 중에서 완료 요청(으)로 바꿨습니다" in log
    assert "표를 고쳐 주세요" in log and "초안 올렸습니다" in log
    assert "바꿨습니다" not in owner.get(f"/posts/{post_id}/thread").text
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
    log = owner.get(f"/tasks/{post_id}/detail").text.split('data-panel="log"')[1]
    assert "팀장님이 담당자를 김담당에서 이담당, 열람자(으)로 바꿨습니다" in log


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
    thread = owner.get(f"/tasks/{post_id}/detail").text
    assert "제목을 보도자료 초안에서 새 제목(으)로" in thread
    assert "기한을 12-01(화)에서 12-03(목) 15:00(으)로" in thread
    assert browser(add_user("남")).get(url).status_code == 404


def test_edit_adds_attachments():
    channel, _, lead, kim, _, _, _ = setup_channel()
    post_id = created_id(create(browser(kim), channel, owner=lead, assignees=[kim]))
    url = f"/tasks/{post_id}/edit"
    author = browser(kim)
    form = author.get(url).text
    assert 'hx-encoding="multipart/form-data"' in form and 'name="files"' in form
    response = author.post(
        url,
        data={"title": "보도자료 초안", "body": ""},
        files=[("files", ("메모.txt", io.BytesIO(b"x")))],
    )
    assert response.status_code == 200
    names = fetch(select(Attachment.file_name).where(Attachment.post_id == post_id))
    assert names == ["메모.txt"]
    assert "붙은 파일: 메모.txt" in author.get(url).text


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


# 2단계: 하위 할 일


def sub(page, parent_id, title, owner, assignees, **extra):
    data = {
        "title": title,
        "body": "",
        "owner": [str(owner.id)],
        "assignees": [str(person.id) for person in assignees],
        **extra,
    }
    return page.post(f"/tasks/{parent_id}/subtasks", data=data)


def tree(lead, kim, channel):
    """보도자료(팀장) > 법무 검토(김) > 조항 확인(김, 담당 이)"""
    page = browser(lead)
    top = created_id(create(page, channel, title="보도자료", owner=lead, assignees=[lead]))
    middle = created_id(sub(page, top, "법무 검토", kim, [kim]))
    leaf = created_id(sub(browser(kim), middle, "조항 확인", kim, [kim]))
    return top, middle, leaf


def test_subtasks_go_three_levels_deep():
    channel, _, lead, kim, _, _, _ = setup_channel()
    top, middle, leaf = tree(lead, kim, channel)
    depths = dict(
        run(_rows(select(Task.post_id, Task.depth).where(Task.post_id.in_([top, middle, leaf]))))
    )
    assert depths == {top: 1, middle: 2, leaf: 3}
    page = browser(kim)
    assert sub(page, leaf, "4단계", kim, [kim]).status_code == 400
    assert page.get(f"/tasks/{leaf}/subtasks/new").status_code == 400
    shown = page.get(f"/tasks/{leaf}").text
    assert f"/tasks/{leaf}/subtasks/new" not in shown
    # 목록 › 상위 1 › 상위 2
    crumbs = shown.split('class="back task-crumbs"')[1].split("</nav>")[0]
    assert f'href="/channels/{channel.id}"' in crumbs
    assert crumbs.index(f'href="/tasks/{top}"') < crumbs.index(f'href="/tasks/{middle}"')
    top_page = browser(lead).get(f"/tasks/{top}").text
    assert "법무 검토" in top_page and "조항 확인" in top_page and "level-2" in top_page
    thread = browser(lead).get(f"/tasks/{top}/detail").text
    assert "하위 할 일 &#39;법무 검토&#39;을(를) 더했습니다" in thread


def _rows(query):
    async def load():
        async with SessionLocal() as session:
            return (await session.execute(query)).all()

    return load()


def test_who_may_add_subtasks():
    channel, _, lead, kim, _, viewer, outsider = setup_channel()
    page = browser(lead)
    top = created_id(create(page, channel, owner=lead, assignees=[viewer]))
    # 상위의 담당자는 쓰기 권한이 없어도 하위를 만든다.
    assert sub(browser(viewer), top, "읽기만 있는 담당자", viewer, [viewer]).status_code == 200
    other = add_user("다른 열람자")
    grant(channel, other, **READ_ONLY)
    assert sub(browser(other), top, "남", other, [other]).status_code == 403
    assert sub(browser(outsider), top, "외부", outsider, [outsider]).status_code == 404
    assert sub(browser(kim), top, "쓰기 권한자", kim, [kim]).status_code == 200


def test_parent_waits_for_open_children():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    top = created_id(create(page, channel, owner=lead, assignees=[kim]))
    first = created_id(sub(page, top, "하나", lead, [lee]))
    second = created_id(sub(page, top, "둘", lead, [lee]))
    refused = act(page, top, "complete", "todo")
    assert refused.status_code == 400 and "2개" in refused.json()["detail"]
    assert act(browser(kim), top, "request", "todo").status_code == 400
    assert act(browser(lee), first, "request", "todo").status_code == 200
    # 완료 요청은 끝난 것으로 보지 않는다.
    assert act(page, top, "complete", "todo").status_code == 400
    assert act(page, first, "complete", "review").status_code == 200
    assert act(page, second, "cancel", "todo").status_code == 200
    assert "하위 1/1" in page.get(f"/channels/{channel.id}/tasks").text
    assert act(page, top, "complete", "todo").status_code == 200


def test_new_or_reopened_child_reopens_done_parents():
    channel, _, lead, kim, _, _, _ = setup_channel()
    top, middle, leaf = tree(lead, kim, channel)
    worker, owner = browser(kim), browser(lead)
    assert act(worker, leaf, "complete", "todo").status_code == 200
    assert act(worker, middle, "complete", "todo").status_code == 200
    assert act(owner, top, "complete", "todo").status_code == 200
    assert act(worker, leaf, "reopen", "done").status_code == 200
    assert [status_of(one) for one in (top, middle, leaf)] == ["doing", "doing", "doing"]
    thread = owner.get(f"/tasks/{top}/detail").text
    assert "다시 열려 진행 중으로 돌아갔습니다" in thread

    assert act(worker, leaf, "complete", "doing").status_code == 200
    assert act(worker, middle, "complete", "doing").status_code == 200
    assert act(owner, top, "complete", "doing").status_code == 200
    assert sub(worker, middle, "새 일", kim, [kim]).status_code == 200
    assert [status_of(one) for one in (top, middle)] == ["doing", "doing"]


def test_cancel_cascades_to_open_children_only():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    top = created_id(create(page, channel, owner=lead, assignees=[kim]))
    done = created_id(sub(page, top, "끝난 일", lead, [lee]))
    open_child = created_id(sub(page, top, "남은 일", kim, [kim]))
    grandchild = created_id(sub(browser(kim), open_child, "더 아래", kim, [kim]))
    assert act(page, done, "complete", "todo").status_code == 200
    assert "2개도 함께 취소됩니다" in page.get(f"/tasks/{top}").text
    assert act(page, top, "cancel", "todo").status_code == 200
    assert [status_of(one) for one in (top, done, open_child, grandchild)] == [
        "canceled",
        "done",
        "canceled",
        "canceled",
    ]
    # 상위가 취소되어 있으면 하위만 되살릴 수 없고, 새 하위도 못 만든다.
    assert act(browser(kim), open_child, "restore", "canceled").status_code == 400
    assert sub(page, top, "늦은 일", lead, [lead]).status_code == 409
    audit = fetch(select(AuditLog).where(AuditLog.action == "task.cancel"))
    assert audit[0].detail["canceled_below"] == [open_child, grandchild]


def test_upper_owner_reassigns_and_cancels_below():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    top, middle, leaf = tree(lead, kim, channel)
    owner = browser(lead)
    # 팀장은 두 단계 아래 할 일의 책임자도 바꾼다.
    assert owner.post(f"/tasks/{leaf}/owner", data={"owner": [str(lee.id)]}).status_code == 200
    assert fetch(select(Task.owner_id).where(Task.post_id == leaf)) == [lee.id]
    assert "상위 할 일의 책임자로서" in owner.get(f"/tasks/{middle}").text
    # 담당자는 그 할 일의 책임자만 바꾼다.
    assert owner.post(f"/tasks/{leaf}/assignees", data={"people": [str(lee.id)]}).status_code == 403
    assert act(owner, leaf, "cancel", "todo").status_code == 200
    # 아래 단계의 책임자는 위를 바꾸지 못한다.
    assert (
        browser(kim).post(f"/tasks/{top}/owner", data={"owner": [str(kim.id)]}).status_code == 403
    )


def test_parent_with_children_cannot_be_deleted():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    top = created_id(create(page, channel, owner=lead, assignees=[kim]))
    child = created_id(sub(page, top, "하위", lead, [kim]))
    assert page.post(f"/posts/{top}/delete").status_code == 409
    assert page.post(f"/posts/{child}/delete").status_code == 200
    assert page.post(f"/posts/{top}/delete").status_code == 200


def test_subtasks_sit_under_parent_and_in_person_tabs():
    channel, _, lead, kim, _, _, _ = setup_channel()
    top, middle, _ = tree(lead, kim, channel)
    page = browser(kim)
    listing = page.get(f"/channels/{channel.id}/tasks").text
    # 하위 할 일은 따로 한 줄을 차지하지 않고 상위 아래에 들여써 나온다.
    assert listing.index("보도자료") < listing.index("법무 검토")
    assert "하위 0/1" in listing
    mine = page.get(f"/channels/{channel.id}/tasks?tab=mine").text
    assert "법무 검토" in mine and "조항 확인" in mine and "보도자료 › 법무 검토" in mine
    messages = run(messages_for(Event("created", channel.id, middle, lead.id), kim.id))
    assert not [name for name, _ in messages if name.startswith("ch-")]


def test_subtasks_are_not_counted_as_new_posts():
    from app.services.unread import unread_counts

    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(kim)
    page.get(f"/channels/{channel.id}")  # 읽은 자리를 만든다.
    tree(lead, kim, channel)

    async def count():
        async with SessionLocal() as session:
            return await unread_counts(session, kim.id, [channel.id])

    # 팀장이 올린 최상위 하나만 센다. 팀장이 만든 2단계 하위는 세지 않는다.
    assert run(count()).get(channel.id) == 1


# 3단계: 할 일을 참조해 결재 올리기


def same_group(channel):
    return SimpleNamespace(id=channel.group_id)


def link_expense(manager, channel, *writers):
    expense = add_channel(
        same_group(channel), "지출결의", "approval", approval_template_md="## 지출 내용"
    )
    for person in writers:
        grant(expense, person, **FULL)
    response = browser(manager).post(
        f"/channels/{channel.id}/task/approval-targets", data={"target_channel_id": expense.id}
    )
    assert response.status_code == 200
    return expense


def raise_task(page, expense, post_id, **data):
    return page.post(
        f"/channels/{expense.id}/approvals",
        data={"title": "부스 계약", "body": "본문", "task_post_id": post_id, **data},
    )


def approval_post_of(response) -> int:
    assert response.status_code == 200, response.text
    return int(response.headers["HX-Redirect"].rsplit("/", 1)[1])


def test_approval_targets_are_set_by_group_manager():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    expense = add_channel(same_group(channel), "지출결의", "approval")
    url = f"/channels/{channel.id}/task/approval-targets"
    assert browser(lead).post(url, data={"target_channel_id": expense.id}).status_code == 403
    talk = add_channel(same_group(channel), "잡담")
    assert browser(manager).post(url, data={"target_channel_id": talk.id}).status_code == 400
    assert browser(manager).post(url, data={"target_channel_id": expense.id}).status_code == 200
    settings = browser(manager).get(f"/channels/{channel.id}/settings").text
    assert "# 지출결의" in settings and "기본" in settings
    assert fetch(select(AuditLog.action).where(AuditLog.action == "task.approval_target"))


def test_owner_and_assignees_raise_approval_with_tree_copy():
    channel, manager, lead, kim, lee, viewer, _ = setup_channel()
    expense = link_expense(manager, channel, lead, kim, viewer)
    page = browser(lead)
    top = created_id(create(page, channel, title="부스 계약", owner=lead, assignees=[kim]))
    child = created_id(sub(page, top, "견적 비교", lee, [lee], due_date="2026-12-04"))
    shown = browser(kim).get(f"/tasks/{top}").text
    assert f"/channels/{expense.id}/approvals/new?task={top}" in shown
    form = browser(kim).get(f"/channels/{expense.id}/approvals/new?task={top}").text
    assert "## 지출 내용" in form and "## 부스 계약" in form
    assert "견적 비교" in form and "이담당" in form and "12-04(금)" in form
    assert f"[원본 할 일](/tasks/{top})" in form
    # 책임자·담당자가 아니면 올릴 수 없다.
    grant(expense, add_user("남"), **FULL)
    assert (
        browser(viewer).get(f"/channels/{expense.id}/approvals/new?task={top}").status_code == 403
    )
    assert raise_task(browser(viewer), expense, top).status_code == 403

    approval_post = approval_post_of(raise_task(browser(kim), expense, top))
    assert "원본 할 일" in browser(kim).get(f"/approvals/{approval_post}").text
    page_text = page.get(f"/tasks/{top}").text
    assert "결재 준비 중" in page_text and "결재 올리기 #" not in page_text
    # 살아 있는 결재가 있으면 다시 올릴 수 없다. 하위는 따로 센다.
    assert raise_task(browser(lead), expense, top).status_code == 409
    # 이담당은 결재 채널 권한이 없어 채널 자체가 보이지 않는다.
    assert raise_task(browser(lee), expense, child).status_code == 404
    grant(expense, lee, **FULL)
    assert raise_task(browser(lee), expense, child).status_code == 200
    thread = page.get(f"/tasks/{top}/detail").text
    assert "김담당님이 # 지출결의 채널에 결재를 올렸습니다" in thread
    assert fetch(select(AuditLog.action).where(AuditLog.action == "task.approval"))


def test_approval_result_is_noted_but_task_status_stays():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    expense = link_expense(manager, channel, lead)
    page = browser(lead)
    post_id = created_id(create(page, channel, owner=lead, assignees=[kim]))
    approval_post = approval_post_of(raise_task(page, expense, post_id))
    assert page.post(f"/approvals/{approval_post}/submit").status_code == 200
    assert "결재 중" in page.get(f"/tasks/{post_id}").text
    assert (
        page.post(f"/approvals/{approval_post}/reject", data={"comment": "다시"}).status_code == 200
    )
    assert status_of(post_id) == "todo"
    thread = page.get(f"/tasks/{post_id}/detail").text
    assert "# 지출결의 채널의 결재가 반려(으)로 끝났습니다" in thread
    # 반려되면 다시 올릴 수 있다.
    assert "결재 올리기 # 지출결의" in page.get(f"/tasks/{post_id}").text
    second = approval_post_of(raise_task(page, expense, post_id))
    assert page.post(f"/approvals/{second}/submit").status_code == 200
    assert page.post(f"/approvals/{second}/approve", data={"comment": ""}).status_code == 200
    assert status_of(post_id) == "todo"
    assert "결재가 승인 완료(으)로 끝났습니다" in page.get(f"/tasks/{post_id}/detail").text


def test_raise_needs_configured_target_and_live_task():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    unlinked = add_channel(same_group(channel), "다른 결재", "approval")
    grant(unlinked, lead, **FULL)
    page = browser(lead)
    post_id = created_id(create(page, channel, owner=lead, assignees=[kim]))
    assert raise_task(page, unlinked, post_id).status_code == 403
    assert "결재 올리기" not in page.get(f"/tasks/{post_id}").text
    expense = link_expense(manager, channel, lead)
    assert act(page, post_id, "cancel", "todo").status_code == 200
    assert raise_task(page, expense, post_id).status_code == 403


def test_copy_is_a_snapshot_and_change_is_flagged():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    expense = link_expense(manager, channel, lead)
    page = browser(lead)
    post_id = created_id(create(page, channel, title="원래 제목", owner=lead, assignees=[kim]))
    approval_post = approval_post_of(
        raise_task(page, expense, post_id, body="## 원래 제목 사본", title="원래 제목")
    )
    assert "바뀐 내용이 있습니다" not in page.get(f"/tasks/{post_id}").text
    page.post(f"/tasks/{post_id}/edit", data={"title": "바뀐 제목", "body": "본문"})
    assert "바뀐 내용이 있습니다" in page.get(f"/tasks/{post_id}").text
    assert "원래 제목 사본" in page.get(f"/approvals/{approval_post}").text


# 채널 목록: 하위 들여쓰기


def test_channel_list_indents_subtasks_under_their_parent():
    channel, _, lead, kim, _, _, _ = setup_channel()
    top, middle, leaf = tree(lead, kim, channel)
    other = created_id(create(browser(lead), channel, title="다른 일", owner=lead, assignees=[kim]))
    text = browser(lead).get(f"/channels/{channel.id}/tasks").text
    assert "task-tree-list" in text
    order = [text.index(f'id="task-row-{one}"') for one in (top, middle, leaf, other)]
    assert order == sorted(order)
    assert f'id="task-row-{middle}" class="flow-row task-row level-2"' in text
    assert f'id="task-row-{leaf}" class="flow-row task-row level-3" data-level="3"' in text
    # 하위는 화살표로 접고 편다. 접힌 상태는 브라우저가 기억한다.
    assert "data-tree-toggle" in text
    # 사람 탭은 들여쓰지 않고 상위 경로를 단다.
    mine = browser(kim).get(f"/channels/{channel.id}/tasks?tab=mine").text
    assert "task-tree-list" not in mine and "보도자료 › 법무 검토" in mine


def test_canceled_subtasks_show_only_in_canceled_and_all_tabs():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    top = created_id(create(page, channel, owner=lead, assignees=[kim]))
    child = created_id(sub(page, top, "그만둔 일", lead, [kim]))
    assert act(page, child, "cancel", "todo").status_code == 200
    assert f"task-row-{child}" not in page.get(f"/channels/{channel.id}/tasks").text
    assert f"task-row-{child}" in page.get(f"/channels/{channel.id}/tasks?tab=all").text


# 4단계: 일정


def make_event(page, channel, title="주간 회의", attendees=(), **extra):
    data = {
        "title": title,
        "start_date": "2030-12-02",
        "start_time": "10:00",
        "end_time": "11:00",
        "location": "3층 회의실",
        "attendees": [str(person.id) for person in attendees],
        **extra,
    }
    return page.post(f"/channels/{channel.id}/events", data=data)


def answer(page, post_id, value):
    return page.post(f"/events/{post_id}/response", data={"answer": value})


def move_to_past(post_id):
    from sqlalchemy import update

    from app.models import ScheduleEvent

    async def go():
        async with SessionLocal() as session:
            await session.execute(
                update(ScheduleEvent)
                .where(ScheduleEvent.post_id == post_id)
                .values(
                    starts_at=datetime(2020, 1, 1, 1, tzinfo=UTC),
                    ends_at=datetime(2020, 1, 1, 2, tzinfo=UTC),
                )
            )
            await session.commit()

    run(go())


def test_create_event_and_attendees_respond():
    channel, _, lead, kim, lee, viewer, outsider = setup_channel()
    page = browser(lead)
    assert "새 일정" in page.get(f"/channels/{channel.id}/events/new").text
    post_id = created_id(make_event(page, channel, attendees=[kim, lee, viewer]))
    shown = page.get(f"/tasks/{post_id}").text
    assert "12-02(월) 10:00–11:00" in shown and "3층 회의실" in shown
    assert "응답 전 3" in shown
    assert answer(browser(kim), post_id, "yes").status_code == 200
    assert answer(browser(viewer), post_id, "maybe").status_code == 200
    assert answer(browser(kim), post_id, "no").status_code == 200  # 바꿀 수 있다
    assert answer(browser(lead), post_id, "yes").status_code == 403  # 참석자가 아니다
    assert answer(browser(kim), post_id, "later").status_code == 400
    shown = page.get(f"/tasks/{post_id}").text
    assert "불참 1 · 미정 1 · 응답 전 1" in shown
    assert browser(outsider).get(f"/tasks/{post_id}").status_code == 404
    assert make_event(page, channel, attendees=[outsider]).status_code == 400
    assert page.get(f"/posts/{post_id}").headers["location"] == f"/tasks/{post_id}"


def test_event_period_rules():
    channel, _, lead, _, _, _, _ = setup_channel()
    page = browser(lead)
    assert make_event(page, channel, end_time="09:00").status_code == 400
    assert make_event(page, channel, end_date="2031-01-10").status_code == 400  # 31일 넘음
    assert make_event(page, channel, start_time="").status_code == 400  # 종일이 아니면 시각 필요
    whole = created_id(
        make_event(
            page, channel, title="워크숍", all_day="true", start_time="", end_date="2030-12-04"
        )
    )
    from app.models import ScheduleEvent

    event = fetch(select(ScheduleEvent).where(ScheduleEvent.post_id == whole))[0]
    # 한국 시간 12-02 0시부터 12-05 0시까지다.
    assert event.starts_at == datetime(2030, 12, 1, 15, tzinfo=UTC)
    assert event.ends_at == datetime(2030, 12, 4, 15, tzinfo=UTC)
    assert "12-02(월)~12-04(수)" in page.get(f"/tasks/{whole}").text
    one_day = created_id(make_event(page, channel, title="창립일", all_day="true", start_time=""))
    assert "12-02(월) 종일" in page.get(f"/tasks/{one_day}").text


def test_author_edits_event_and_responses_stay():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(make_event(page, channel, attendees=[kim, lee]))
    assert answer(browser(kim), post_id, "yes").status_code == 200
    url = f"/events/{post_id}/edit"
    assert browser(kim).get(url).status_code == 403
    assert page.get(url).status_code == 200
    response = page.post(
        url,
        data={
            "title": "주간 회의",
            "start_date": "2030-12-02",
            "start_time": "14:00",
            "end_time": "15:00",
            "location": "5층 회의실",
            "attendees": [str(kim.id)],
        },
    )
    assert response.status_code == 200
    shown = page.get(f"/tasks/{post_id}").text
    assert "14:00–15:00" in shown and "5층 회의실" in shown and "참석 1" in shown
    assert "이담당" not in shown.split('id="event-attendees"')[1].split("</section>")[0]
    thread = page.get(f"/tasks/{post_id}/detail").text
    assert "일시를 12-02(월) 10:00–11:00에서 12-02(월) 14:00–15:00(으)로" in thread
    assert "장소를 3층 회의실에서 5층 회의실(으)로" in thread
    assert "참석자를 김담당, 이담당에서 김담당(으)로" in thread


def test_cancel_and_past_events_are_locked():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    canceled = created_id(make_event(page, channel, attendees=[kim]))
    assert page.post(f"/events/{canceled}/cancel").status_code == 200
    assert "일정 취소" not in page.get(f"/tasks/{canceled}").text
    assert answer(browser(kim), canceled, "yes").status_code == 409
    assert page.post(f"/events/{canceled}/cancel").status_code == 409
    assert "님이 일정을 취소했습니다" in page.get(f"/tasks/{canceled}/detail").text
    past = created_id(make_event(page, channel, title="지난 회의", attendees=[kim]))
    move_to_past(past)
    assert page.get(f"/events/{past}/edit").status_code == 403
    assert answer(browser(kim), past, "yes").status_code == 409
    # 쓰레드는 계속 쓴다.
    assert browser(kim).post(f"/posts/{past}/replies", data={"body": "회의록"}).status_code == 200


def test_events_stay_out_of_list():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    soon = created_id(make_event(page, channel, title="다가오는 회의", attendees=[kim]))
    opened = page.get(f"/channels/{channel.id}").text
    # 일정은 목록에 두지 않고 달력에만 보인다.
    assert "다가오는 회의" not in opened and "다가오는 일정" not in opened
    assert "지난 일정" not in opened
    assert 'data-open-mode="inline"' in opened and 'data-open-mode="page"' in opened
    fallback = page.get(f"/channels/{channel.id}/tasks?tab=events").text
    assert "다가오는 회의" not in fallback and 'aria-current="true"' in fallback
    assert "다가오는 회의" in page.get(f"/channels/{channel.id}?view=calendar&month=2030-12").text
    messages = run(messages_for(Event("created", channel.id, soon, lead.id), kim.id))
    assert not [name for name, _ in messages if name.startswith("ch-")]


def test_event_delete_and_audit():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(make_event(page, channel, attendees=[kim]))
    assert page.post(f"/posts/{post_id}/delete").status_code == 200
    assert browser(kim).get(f"/tasks/{post_id}").status_code == 404
    actions = fetch(select(AuditLog.action).where(AuditLog.target_id == post_id))
    assert "event.create" in actions and "post.delete" in actions


# 5단계: 보드와 달력


def move(page, post_id, before, after, note=""):
    return page.post(f"/tasks/{post_id}/move", data={"from": before, "to": after, "note": note})


def test_view_switch_and_default_view():
    channel, manager, lead, _, _, _, _ = setup_channel()
    page = browser(lead)
    assert 'id="task-list"' in page.get(f"/channels/{channel.id}").text
    assert "task-board" in page.get(f"/channels/{channel.id}?view=board").text
    assert "calendar-grid" in page.get(f"/channels/{channel.id}?view=calendar").text
    url = f"/channels/{channel.id}/task/default-view"
    assert page.post(url, data={"view": "board"}).status_code == 403
    assert browser(manager).post(url, data={"view": "wall"}).status_code == 400
    assert browser(manager).post(url, data={"view": "calendar"}).status_code == 200
    assert "calendar-grid" in page.get(f"/channels/{channel.id}").text
    assert 'id="task-list"' in page.get(f"/channels/{channel.id}?view=list").text


def test_board_columns_and_drag_rules():
    channel, _, lead, kim, _, _, _ = setup_channel()
    owner, worker = browser(lead), browser(kim)
    top = created_id(create(owner, channel, title="보드 할 일", owner=lead, assignees=[kim]))
    child = created_id(sub(owner, top, "보드 하위", lead, [kim]))
    shown = worker.get(f"/channels/{channel.id}/board").text
    assert shown.count('class="board-card') == 2 and "보드 할 일 ›" not in shown
    assert 'data-status="todo" draggable="true"' in shown
    # 담당자는 완료 요청 칸까지, 책임자는 완료 칸까지 옮긴다.
    assert move(worker, child, "todo", "doing").status_code == 200
    assert move(worker, child, "doing", "done").status_code == 403
    assert move(worker, child, "doing", "todo").status_code == 400  # 없는 짝
    response = move(worker, child, "doing", "review")
    assert response.status_code == 200 and "task-board" in response.text
    assert move(owner, child, "review", "doing").status_code == 400  # 사유 필요
    assert move(owner, child, "review", "doing", "다시").status_code == 200
    assert move(owner, child, "doing", "done").status_code == 200
    assert status_of(child) == "done"
    mine = browser(add_user("남")).get(f"/channels/{channel.id}/board?mine=true")
    assert mine.status_code == 404  # 채널 권한 없음
    assert "보드 하위" in worker.get(f"/channels/{channel.id}/board?mine=true").text


def test_calendar_places_events_and_due_tasks():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    create(page, channel, title="원고 마감", owner=lead, assignees=[kim], due_date="2030-12-03")
    make_event(page, channel, title="워크숍", all_day="true", start_time="", end_date="2030-12-05")
    canceled = created_id(make_event(page, channel, title="취소한 회의"))
    page.post(f"/events/{canceled}/cancel")
    text = page.get(f"/channels/{channel.id}/calendar?month=2030-12").text
    assert "2030년 12월" in text and "원고 마감" in text
    assert text.count("워크숍") >= 4  # 12-02~12-05 날마다
    assert "continues" in text and "취소한 회의" not in text
    day = page.get(f"/channels/{channel.id}/calendar/day?date=2030-12-03").text
    assert "원고 마감" in day and "워크숍" in day and "마감 · 시작 전" in day
    assert page.get(f"/channels/{channel.id}/calendar/day?date=nope").status_code == 400
    week = page.get(f"/channels/{channel.id}/calendar?month=2030-12&week=2030-12-01").text
    assert "12-01 주" in week


# 시작일


def start_of(post_id):
    return fetch(select(Task.start_date).where(Task.post_id == post_id))[0]


def test_start_date_is_optional_and_checked_against_due():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(
        create(
            page,
            channel,
            owner=lead,
            assignees=[kim],
            start_date="2030-12-01",
            due_date="2030-12-05",
        )
    )
    assert start_of(post_id) == date(2030, 12, 1)
    shown = page.get(f"/tasks/{post_id}").text
    assert "12-01(일)" in shown
    assert "12-01(일) ~ " in page.get(f"/channels/{channel.id}/tasks").text
    late = create(
        page, channel, owner=lead, assignees=[kim], start_date="2030-12-09", due_date="2030-12-05"
    )
    assert late.status_code == 400 and "시작일은 기한보다" in late.json()["detail"]
    assert create(page, channel, owner=lead, assignees=[kim], start_date="nope").status_code == 400
    child = created_id(sub(page, post_id, "하위", lead, [kim], start_date="2030-12-02"))
    assert start_of(child) == date(2030, 12, 2)


def test_start_fills_empty_start_date_with_today():
    from app.services.tasks import today

    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    empty = created_id(create(page, channel, owner=lead, assignees=[kim]))
    planned = created_id(
        create(page, channel, owner=lead, assignees=[kim], start_date="2030-12-01")
    )
    assert act(browser(kim), empty, "start", "todo").status_code == 200
    assert start_of(empty) == today()
    assert "시작일을 없음에서" in page.get(f"/tasks/{empty}/detail").text
    # 정해 둔 시작일은 그대로 둔다.
    assert act(browser(kim), planned, "start", "todo").status_code == 200
    assert start_of(planned) == date(2030, 12, 1)
    # 보드에서 끌어 시작해도 같다.
    dragged = created_id(create(page, channel, owner=lead, assignees=[kim]))
    assert move(browser(kim), dragged, "todo", "doing").status_code == 200
    assert start_of(dragged) == today()


def test_only_owner_changes_start_date():
    channel, _, lead, kim, _, _, _ = setup_channel()
    post_id = created_id(create(browser(kim), channel, owner=lead, assignees=[kim]))
    url = f"/tasks/{post_id}/edit"
    browser(kim).post(
        url, data={"title": "보도자료 초안", "body": "본문", "start_date": "2030-12-01"}
    )
    assert start_of(post_id) is None  # 작성자는 시작일을 못 바꾼다
    response = browser(lead).post(
        url, data={"title": "보도자료 초안", "body": "본문", "start_date": "2030-12-01"}
    )
    assert response.status_code == 200 and start_of(post_id) == date(2030, 12, 1)
    assert "시작일을 없음에서 12-01(일)(으)로" in browser(lead).get(f"/tasks/{post_id}/detail").text
    assert fetch(select(AuditLog.action).where(AuditLog.action == "task.start_date"))


def test_calendar_marks_start_progress_due_and_done():
    from app.services.tasks import today

    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    now_day = today()
    month = now_day.strftime("%Y-%m")
    first = now_day.replace(day=1).isoformat()
    # 이번 달 1일에 시작해 아직 진행 중이고, 기한은 먼 할 일
    running = created_id(
        create(page, channel, title="진행 중인 일", owner=lead, assignees=[kim], start_date=first)
    )
    # 기한이 지난 할 일
    created_id(
        create(page, channel, title="늦은 일", owner=lead, assignees=[kim], due_date="2020-01-01")
    )
    # 오늘 끝낸 할 일
    done = created_id(create(page, channel, title="끝낸 일", owner=lead, assignees=[lead]))
    act(page, done, "complete", "todo")
    text = page.get(f"/channels/{channel.id}/calendar?month={month}").text
    assert "phase-start" in text and "phase-progress" in text and "phase-done" in text
    day = page.get(f"/channels/{channel.id}/calendar/day?date={now_day.isoformat()}").text
    if now_day.day != 1:
        assert "진행 · 시작 전" in day  # 1일에 시작해 오늘 진행
    assert "종료 · 완료" in day and "끝낸 일" in day
    # 기한 지난 일은 기한 날에 기한 지남으로, 시작하지 않았으면 오늘에는 없다.
    old = page.get(f"/channels/{channel.id}/calendar/day?date=2020-01-01").text
    assert "기한 지남 · 시작 전" in old
    assert "늦은 일" not in day
    # 시작을 누르면 오늘이 시작일이고 그날은 시작으로 보인다.
    late = created_id(create(page, channel, title="오늘 시작", owner=lead, assignees=[kim]))
    act(browser(kim), late, "start", "todo")
    day = page.get(f"/channels/{channel.id}/calendar/day?date={now_day.isoformat()}").text
    assert "시작 · 진행 중" in day
    assert running


def test_weekly_calendar_shows_every_item():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    for number in range(5):
        create(
            page,
            channel,
            title=f"마감 {number}",
            owner=lead,
            assignees=[kim],
            due_date="2030-12-03",
        )
    week = page.get(f"/channels/{channel.id}/calendar?mode=week&week=2030-12-03").text
    assert "calendar-weekly" in week and "2030년 12월 01일 ~ 12월 07일" in week
    assert all(f"마감 {number}" in week.split('class="calendar-week"')[0] for number in range(5))
    month = page.get(f"/channels/{channel.id}/calendar?month=2030-12").text
    assert "+2" in month  # 월간은 칸마다 셋까지
    assert "calendar-weekly" in page.get(f"/channels/{channel.id}?view=calendar&mode=week").text


def test_calendar_marks_weekends_and_public_holidays():
    """달력은 일요일·공휴일(대체 공휴일 포함)을 빨강, 토요일을 파랑으로 칠한다."""
    from datetime import date

    from app.services.task_views import Day, holiday_name

    assert holiday_name(date(2026, 9, 25)) == "추석"
    assert holiday_name(date(2026, 10, 5)) == "개천절 대체 휴일"
    assert holiday_name(date(2026, 1, 1)) == "신정"
    assert holiday_name(date(2026, 9, 30)) is None
    tones = {day: Day(date(2026, 10, day), True, False).tone for day in (3, 4, 5, 6, 10)}
    assert tones == {
        3: "is-off",
        4: "is-off",
        5: "is-off",
        6: "",
        10: "is-sat",
    }  # 3일은 토요일 개천절

    channel, _, lead, _, _, _, _ = setup_channel()
    page = browser(lead)
    month = page.get(f"/channels/{channel.id}/calendar?month=2026-09").text
    assert month.count("calendar-holiday") >= 3 and "추석 전날" in month
    week = page.get(f"/channels/{channel.id}/calendar?mode=week&week=2026-10-04").text
    assert "개천절 대체 휴일" in week and 'class="is-off"' in week


# 7단계: 검색과 감사 로그


def test_search_finds_tasks_subtasks_and_events():
    channel, _, lead, kim, _, _, outsider = setup_channel()
    page = browser(lead)
    top = created_id(create(page, channel, title="부스 견적 비교", owner=lead, assignees=[kim]))
    child = created_id(sub(page, top, "부스 도면 받기", lead, [kim]))
    event = created_id(make_event(page, channel, title="부스 현장 점검"))
    found = browser(kim).get("/search?q=부스").text
    for post_id in (top, child, event):
        assert f'href="/posts/{post_id}"' in found
    assert "부스 견적 비교" in found and "부스 현장 점검" in found
    assert page.get(f"/posts/{child}").headers["location"] == f"/tasks/{child}"
    hidden = browser(outsider).get("/search?q=부스").text
    assert "부스 견적 비교" not in hidden and "부스 현장 점검" not in hidden


def test_audit_detail_names_people_for_task_changes():
    from app.services.audit_view import Names, action_label, describe

    channel, _, lead, kim, lee, _, _ = setup_channel()
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    browser(lead).post(f"/tasks/{post_id}/assignees", data={"people": [str(lee.id)]})
    log = fetch(select(AuditLog).where(AuditLog.action == "task.assignees"))[0]

    async def described():
        async with SessionLocal() as session:
            row = await session.get(AuditLog, log.id)
            names = Names()
            names.want_detail(row)
            await names.load(session)
            return describe(names, row)

    detail = run(described())
    assert action_label("task.assignees") == "할 일 담당자 변경"
    assert detail.changes[0].before.startswith("김담당")
    assert detail.changes[0].after.startswith("이담당")


def test_tasks_cannot_be_pinned():
    channel, manager, lead, kim, _, _, _ = setup_channel()
    grant(channel, manager, **READ_ONLY)
    post_id = created_id(create(browser(lead), channel, owner=lead, assignees=[kim]))
    assert browser(manager).post(f"/posts/{post_id}/pin").status_code == 400
    assert "/pin" not in browser(manager).get(f"/tasks/{post_id}").text


# 채널 화면: 목록에서 펼친 상세와 올리기·고치기 팝업


def from_channel(page, url, channel, **kwargs):
    """채널 화면에서 보낸 요청. htmx가 지금 주소를 HX-Current-URL로 붙인다."""
    headers = {
        "X-CSRF-Token": page.token,
        "HX-Request": "true",
        "HX-Current-URL": f"http://testserver/channels/{channel.id}?view=list",
    }
    return page.http.post(url, headers=headers, **kwargs)


def test_list_item_expands_detail_with_thread_link():
    channel, _, lead, kim, _, _, outsider = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="견적 비교", owner=lead, assignees=[kim]))
    listing = page.get(f"/channels/{channel.id}").text
    assert f'data-task-detail="{post_id}"' in listing and "data-task-modal" in listing
    detail = page.get(f"/tasks/{post_id}/detail").text
    assert 'class="task-detail"' in detail and f'data-thread="/posts/{post_id}/thread"' in detail
    assert "task-facts" in detail and "<html" not in detail
    assert f'href="/tasks/{post_id}/edit" data-task-modal' in detail
    assert browser(outsider).get(f"/tasks/{post_id}/detail").status_code in (403, 404)
    event_id = int(make_event(page, channel).headers["HX-Redirect"].rsplit("/", 1)[1])
    event = page.get(f"/tasks/{event_id}/detail").text
    assert "event-facts" in event and "3층 회의실" in event


def test_forms_render_inside_popup_when_asked():
    channel, _, lead, _, _, _, _ = setup_channel()
    page = browser(lead)
    popup = {"HX-Request": "true", "HX-Target": "task-modal-body"}
    form = page.get(f"/channels/{channel.id}/tasks/new", headers=popup).text
    assert "<html" not in form and "새 할 일" in form and 'name="owner"' in form
    event_form = page.get(f"/channels/{channel.id}/events/new", headers=popup).text
    assert "<html" not in event_form and "새 일정" in event_form
    assert "<html" in page.get(f"/channels/{channel.id}/tasks/new").text


def test_saving_from_channel_screen_stays_and_signals():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    data = {"title": "팝업 할 일", "body": "", "owner": [str(lead.id)], "assignees": [str(kim.id)]}
    made = from_channel(page, f"/channels/{channel.id}/tasks", channel, data=data)
    assert "HX-Redirect" not in made.headers
    saved = json.loads(made.headers["HX-Trigger"])["task-saved"]
    assert saved["created"] is True
    post_id = saved["id"]
    started = from_channel(
        page, f"/tasks/{post_id}/status", channel, data={"action": "start", "from": "todo"}
    )
    assert json.loads(started.headers["HX-Trigger"]) == {
        "task-saved": {"id": post_id, "created": False}
    }
    # 할 일 화면에서 보내면 예전처럼 그 화면으로 돌아간다.
    assert (
        act(browser(kim), post_id, "request", "doing").headers["HX-Redirect"] == f"/tasks/{post_id}"
    )


def test_board_and_calendar_items_return_to_their_view():
    """보드·달력에서 연 할 일·일정은 위쪽 되돌아가기가 그 보기(보던 달·주)로 간다."""
    from urllib.parse import quote, unquote

    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(
        create(
            page, channel, title="보드 할 일", owner=lead, assignees=[kim], due_date="2030-12-03"
        )
    )
    board = page.get(f"/channels/{channel.id}?view=board").text
    back = f"/channels/{channel.id}?view=board"
    assert f"/tasks/{post_id}?back={quote(back, safe='/')}" in board
    shown = page.get(f"/tasks/{post_id}", params={"back": back}).text
    assert 'task-crumbs" aria-label="위치">' in shown
    assert f'<a href="{back}">' in shown.replace("&amp;", "&")
    assert f"{channel.name} 보드" in shown

    week = page.get(f"/channels/{channel.id}/calendar?mode=week&week=2030-12-03").text
    link = unquote(week.split(f"/tasks/{post_id}?back=")[1].split('"')[0]).replace("&amp;", "&")
    assert link == f"/channels/{channel.id}?view=calendar&month=2030-12&week=2030-12-01&mode=week"
    shown = page.get(f"/tasks/{post_id}", params={"back": link}).text
    assert f"{channel.name} 달력" in shown
    restored = page.get(link).text
    assert "calendar-weekly" in restored and "2030년 12월 01일" in restored

    # 다른 채널이나 바깥 주소는 받지 않는다.
    for bad in ("https://evil.example/", "/channels/999?view=board", f"/channels/{channel.id}"):
        shown = page.get(f"/tasks/{post_id}", params={"back": bad}).text
        assert "evil" not in shown and f"{channel.name} 보드" not in shown
    # 할 일 화면에서 상태를 바꾸면 되돌아갈 곳을 그대로 둔다.
    headers = {
        "X-CSRF-Token": page.token,
        "HX-Request": "true",
        "HX-Current-URL": f"http://testserver/tasks/{post_id}?back={quote(back)}",
    }
    moved = page.http.post(
        f"/tasks/{post_id}/status", headers=headers, data={"action": "start", "from": "todo"}
    )
    assert moved.headers["HX-Redirect"] == f"/tasks/{post_id}?back={quote(back)}"


def test_detail_is_grouped_into_tabs():
    """상세 탭은 내용·담당·상태 순서다. 하위 할 일 탭은 전체 화면에만 있다."""
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="탭 할 일", owner=lead, assignees=[kim]))
    sub(page, post_id, "하위 하나", lead, [kim])

    def tabs(html):
        bar = html.split('class="tab-bar"')[1].split("</div>")[0]
        return [part.split('"')[0] for part in bar.split('data-tab="')[1:]]

    full = page.get(f"/tasks/{post_id}").text
    inline = page.get(f"/tasks/{post_id}/detail").text
    assert tabs(full) == ["content", "people", "status", "log", "tree"]
    assert tabs(inline) == ["content", "people", "status", "log"]
    for html in (full, inline):
        content = html.split('data-panel="content"')[1].split('data-panel="people"')[0]
        assert f'id="post-{post_id}"' in content and "/edit" in content
        people = html.split('data-panel="people"')[1].split('data-panel="status"')[0]
        assert "담당자 저장" in people
        status = html.split('data-panel="status"')[1]
        assert "task-facts" in status and "시작일" in status
    assert "0/1" in full.split('class="tab-bar"')[1].split("</div>")[0]
    # 담당자에게도 담당 탭은 있지만 바꾸는 칸은 없다.
    seen = browser(kim).get(f"/tasks/{post_id}/detail").text
    assert 'data-tab="people"' in seen and "담당자 저장" not in seen
    event_id = int(
        make_event(page, channel, attendees=[kim]).headers["HX-Redirect"].rsplit("/", 1)[1]
    )
    invited = browser(kim).get(f"/tasks/{event_id}").text
    assert tabs(invited) == ["content", "people", "status", "log"] and "tab-dot" in invited


def test_people_tab_explains_why_it_cannot_change():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="끝낼 일", owner=lead, assignees=[kim]))
    shown = page.get(f"/tasks/{post_id}").text
    assert "담당자 저장" in shown and "책임자 저장" in shown
    # 담당자는 이름만 보고, 누가 바꾸는지 안내를 받는다.
    seen = browser(kim).get(f"/tasks/{post_id}").text
    assert "팀장" in seen and "담당자 저장" not in seen and "담당자는 책임자가" in seen
    assert act(page, post_id, "complete", "todo").status_code == 200
    # 끝난 할 일은 책임자도 바꾸지 못한다. 이름은 그대로 보이고 까닭을 알린다.
    done = page.get(f"/tasks/{post_id}").text
    assert "담당자 저장" not in done and "책임자 저장" not in done
    assert "완료한 할 일은 담당자와 책임자를 바꿀 수 없습니다" in done and "다시 열어" in done
    assert "김담당" in done.split('id="task-people"')[1].split("</dl>")[0]


def test_list_row_strikes_done_and_shows_replies_below():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="줄 그을 일", owner=lead, assignees=[kim]))
    assert page.post(f"/posts/{post_id}/replies", data={"body": "확인"}).status_code == 200
    row = page.get(f"/channels/{channel.id}/tasks").text.split(f'id="task-row-{post_id}"')[1]
    row = row.split("</li>")[0]
    # 답글은 소통 채널처럼 아래 줄에 두고 쓰레드를 연다.
    assert "💬 답글 1" in row and f'hx-get="/posts/{post_id}/thread"' in row
    assert act(page, post_id, "complete", "todo").status_code == 200
    done = page.get(f"/channels/{channel.id}/tasks?tab=done").text
    assert f'id="task-row-{post_id}" class="flow-row task-row level-1 is-done"' in done


def test_new_reply_count_until_thread_is_opened():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="답글 셀 일", owner=lead, assignees=[kim]))
    worker = browser(kim)

    def row(who):
        text = who.get(f"/channels/{channel.id}/tasks").text
        return text.split(f'id="task-row-{post_id}"')[1].split("</li>")[0]

    for body in ("첫째", "둘째"):
        assert worker.post(f"/posts/{post_id}/replies", data={"body": body}).status_code == 200
    # 남이 단 답글만 센다. 쓴 사람에게는 새 답글이 없다.
    assert "새 2" in row(page) and "reply-new" not in row(worker)
    # 쓰레드를 열면 본 것으로 친다.
    assert page.get(f"/posts/{post_id}/thread").status_code == 200
    assert "reply-new" not in row(page)
    assert worker.post(f"/posts/{post_id}/replies", data={"body": "셋째"}).status_code == 200
    assert "새 1" in row(page)
    # 쓰레드를 연 채 받은 답글은 브라우저가 읽음을 알린다.
    assert page.post(f"/posts/{post_id}/read").status_code == 204
    assert "reply-new" not in row(page)
    # 답글을 달면 그 앞의 답글도 본 것이다.
    assert worker.post(f"/posts/{post_id}/replies", data={"body": "넷째"}).status_code == 200
    assert page.post(f"/posts/{post_id}/replies", data={"body": "확인"}).status_code == 200
    assert "reply-new" not in row(page) and "새 1" in row(worker)


def test_replies_before_the_feature_are_not_new():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="예전 일", owner=lead, assignees=[kim]))
    assert (
        browser(kim).post(f"/posts/{post_id}/replies", data={"body": "예전 답글"}).status_code
        == 200
    )
    assert "새 1" in page.get(f"/channels/{channel.id}/tasks").text

    async def move_baseline():
        async with SessionLocal() as session:
            last = await session.scalar(select(func.max(Post.id)))
            # 마이그레이션이 넣는 기준 번호. 시험 DB는 시험마다 비우므로 여기서 넣는다.
            session.add(AppState(key="thread_read_baseline", value=last))
            await session.commit()

    run(move_baseline())
    # 기능을 넣기 전 답글은 본 것으로 친다.
    assert "reply-new" not in page.get(f"/channels/{channel.id}/tasks").text


def test_content_tab_repeats_status_buttons_left_of_edit():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    post_id = created_id(create(page, channel, title="단추 볼 일", owner=lead, assignees=[kim]))
    content = page.get(f"/tasks/{post_id}").text.split('data-panel="content"')[1]
    content = content.split('data-panel="people"')[0]
    # 상태 단추가 내용 아래에도 있고, 고치기는 그 뒤(오른쪽)에 온다.
    assert 'name="action" value="complete"' in content
    assert content.index('value="complete"') < content.index("고치기")
    # 담당자의 완료 요청은 의견 칸이 있는 상태 탭으로 보낸다.
    worker = browser(kim).get(f"/tasks/{post_id}").text.split('data-panel="content"')[1]
    assert 'data-goto-tab="status">완료 요청' in worker.split('data-panel="people"')[0]


def test_only_top_tasks_get_project_icon():
    channel, _, lead, kim, _, _, _ = setup_channel()
    top, middle, leaf = tree(lead, kim, channel)
    text = browser(lead).get(f"/channels/{channel.id}/tasks").text

    def row(post_id):
        return text.split(f'id="task-row-{post_id}"')[1].split("</li>")[0]

    # 최상위(프로젝트)에만 아이콘을 붙인다.
    assert 'aria-label="프로젝트"' in row(top)
    assert "task-icon" not in row(middle) and "task-icon" not in row(leaf)
    assert "📁" in browser(lead).get(f"/tasks/{top}").text.split('class="task-title"')[1][:200]
