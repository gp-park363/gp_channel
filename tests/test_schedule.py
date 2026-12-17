"""일정 메뉴: 개인 일정과, 내 일정·할 일을 모은 달력(task_channel.md 8절)."""

from datetime import UTC, datetime

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models import AuditLog, Channel, Post, ScheduleEvent
from tests.conftest import add_user, browser, run
from tests.test_tasks import create, created_id, fetch, setup_channel


def make_event(page, title="주간 회의", attendees=(), **extra):
    data = {
        "title": title,
        "start_date": "2030-12-02",
        "start_time": "10:00",
        "end_time": "11:00",
        "location": "3층 회의실",
        "attendees": [str(person.id) for person in attendees],
        **extra,
    }
    return page.post("/schedule", data=data)


def answer(page, post_id, value):
    return page.post(f"/events/{post_id}/response", data={"answer": value})


def move_to_past(post_id):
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


def test_create_personal_event_and_attendees_respond():
    lead, kim, lee, outsider = (add_user(name) for name in ("팀장", "김", "이", "외부인"))
    page = browser(lead)
    assert "새 일정" in page.get("/schedule/new").text
    made = make_event(page, attendees=[kim, lee])
    assert made.headers["HX-Redirect"].startswith("/schedule/")
    post_id = created_id(made)
    # 일정은 시스템 그룹의 일정 채널 하나에 모인다.
    channel_type = fetch(
        select(Channel.type).join(Post, Post.channel_id == Channel.id).where(Post.id == post_id)
    )
    assert channel_type == ["schedule"]
    shown = page.get(f"/schedule/{post_id}").text
    assert "12-02(월) 10:00–11:00" in shown and "3층 회의실" in shown and "응답 전 2" in shown
    assert answer(browser(kim), post_id, "yes").status_code == 200
    assert answer(browser(kim), post_id, "no").status_code == 200  # 바꿀 수 있다
    assert answer(browser(lead), post_id, "yes").status_code == 403  # 참석자가 아니다
    assert answer(browser(kim), post_id, "later").status_code == 400
    assert "불참 1 · 응답 전 1" in page.get(f"/schedule/{post_id}").text
    # 올린 사람과 참석자만 본다. 예전 주소는 일정 화면으로 옮긴다.
    assert browser(lee).get(f"/schedule/{post_id}").status_code == 200
    assert browser(outsider).get(f"/schedule/{post_id}").status_code == 404
    old = page.get(f"/tasks/{post_id}?back=/schedule")
    assert old.status_code == 303
    assert old.headers["location"] == f"/schedule/{post_id}?back=/schedule"


def test_attendees_can_be_anyone_active():
    lead = add_user("팀장")
    stranger = add_user("다른 부서")
    gone = add_user("퇴사자", status="inactive")
    page = browser(lead)
    assert make_event(page, attendees=[stranger]).status_code == 200
    assert make_event(page, attendees=[gone]).status_code == 400
    found = page.get("/schedule/people?q=다른").json()
    assert [row["name"] for row in found] == ["다른 부서"]


def test_event_detail_tabs_and_unanswered_dot():
    lead, kim = add_user("팀장"), add_user("김")
    post_id = created_id(make_event(browser(lead), attendees=[kim]))
    shown = browser(kim).get(f"/schedule/{post_id}").text
    bar = shown.split('class="tab-bar"')[1].split("</div>")[0]
    tabs = [part.split('"')[0] for part in bar.split('data-tab="')[1:]]
    assert tabs == ["content", "people", "status", "log"] and "tab-dot" in shown


def test_event_period_rules():
    page = browser(add_user("팀장"))
    assert make_event(page, end_time="09:00").status_code == 400
    assert make_event(page, end_date="2031-01-10").status_code == 400  # 31일 넘음
    assert make_event(page, start_time="").status_code == 400  # 종일이 아니면 시각 필요
    whole = created_id(
        make_event(page, title="워크숍", all_day="true", start_time="", end_date="2030-12-04")
    )
    event = fetch(select(ScheduleEvent).where(ScheduleEvent.post_id == whole))[0]
    # 한국 시간 12-02 0시부터 12-05 0시까지다.
    assert event.starts_at == datetime(2030, 12, 1, 15, tzinfo=UTC)
    assert event.ends_at == datetime(2030, 12, 4, 15, tzinfo=UTC)
    assert "12-02(월)~12-04(수)" in page.get(f"/schedule/{whole}").text
    one_day = created_id(make_event(page, title="창립일", all_day="true", start_time=""))
    assert "12-02(월) 종일" in page.get(f"/schedule/{one_day}").text


def test_author_edits_event_and_responses_stay():
    lead, kim, lee = (add_user(name) for name in ("팀장", "김담당", "이담당"))
    page = browser(lead)
    post_id = created_id(make_event(page, attendees=[kim, lee]))
    assert answer(browser(kim), post_id, "yes").status_code == 200
    url = f"/events/{post_id}/edit"
    assert browser(kim).get(url).status_code == 403
    assert page.get(url).status_code == 200
    data = {
        "title": "주간 회의",
        "start_date": "2030-12-02",
        "start_time": "14:00",
        "end_time": "15:00",
        "location": "5층 회의실",
        "attendees": [str(kim.id)],
    }
    assert page.post(url, data=data).status_code == 200
    shown = page.get(f"/schedule/{post_id}").text
    assert "14:00–15:00" in shown and "5층 회의실" in shown and "참석 1" in shown
    assert "이담당" not in shown.split('id="event-attendees"')[1].split("</section>")[0]
    assert "일시를 12-02(월) 10:00–11:00에서 12-02(월) 14:00–15:00(으)로" in shown
    assert "참석자를 김담당, 이담당에서 김담당(으)로" in shown
    # 참석자에서 빠지면 더는 볼 수 없다.
    assert browser(lee).get(f"/schedule/{post_id}").status_code == 404


def test_cancel_and_past_events_are_locked():
    lead, kim = add_user("팀장"), add_user("김")
    page = browser(lead)
    canceled = created_id(make_event(page, attendees=[kim]))
    assert page.post(f"/events/{canceled}/cancel").status_code == 200
    shown = page.get(f"/schedule/{canceled}").text
    assert "일정 취소</button>" not in shown and "님이 일정을 취소했습니다" in shown
    assert answer(browser(kim), canceled, "yes").status_code == 409
    assert page.post(f"/events/{canceled}/cancel").status_code == 409
    past = created_id(make_event(page, title="지난 회의", attendees=[kim]))
    move_to_past(past)
    assert page.get(f"/events/{past}/edit").status_code == 403
    assert answer(browser(kim), past, "yes").status_code == 409
    # 쓰레드는 참석자끼리 계속 쓴다. 남은 쓸 수 없다.
    reply = {"body": "회의록"}
    assert browser(kim).post(f"/posts/{past}/replies", data=reply).status_code == 200
    assert browser(kim).get(f"/posts/{past}/thread").status_code == 200
    assert browser(add_user("남")).post(f"/posts/{past}/replies", data=reply).status_code == 404


def test_event_delete_and_audit():
    lead, kim = add_user("팀장"), add_user("김")
    page = browser(lead)
    post_id = created_id(make_event(page, attendees=[kim]))
    assert page.post(f"/posts/{post_id}/delete").status_code == 200
    assert browser(kim).get(f"/schedule/{post_id}").status_code == 404
    actions = fetch(select(AuditLog.action).where(AuditLog.target_id == post_id))
    assert "event.create" in actions and "post.delete" in actions


def test_calendar_shows_my_events_and_my_tasks():
    channel, _, lead, kim, lee, _, _ = setup_channel()
    page = browser(lead)
    create(page, channel, title="원고 마감", owner=lead, assignees=[kim], due_date="2030-12-03")
    create(page, channel, title="남의 일", owner=lee, assignees=[lee], due_date="2030-12-03")
    make_event(page, title="워크숍", all_day="true", start_time="", end_date="2030-12-05")
    canceled = created_id(make_event(page, title="취소한 회의"))
    page.post(f"/events/{canceled}/cancel")
    make_event(browser(lee), title="이의 개인 일정")
    invited = make_event(browser(lee), title="초대받은 회의", attendees=[lead])
    text = page.get("/schedule?month=2030-12").text
    assert "2030년 12월" in text and "원고 마감" in text and "워크숍" in text
    assert text.count("워크숍") >= 4  # 12-02~12-05 날마다
    assert "초대받은 회의" in text and f'href="/schedule/{created_id(invited)}?back=' in text
    assert "남의 일" not in text and "이의 개인 일정" not in text and "취소한 회의" not in text
    # 담당자에게도 할 일이 보인다.
    assert "원고 마감" in browser(kim).get("/schedule/calendar?month=2030-12").text
    day = page.get("/schedule/calendar/day?date=2030-12-03").text
    assert "원고 마감" in day and "워크숍" in day and "일정 · " in day
    assert page.get("/schedule/calendar/day?date=nope").status_code == 400
    week = page.get("/schedule/calendar?mode=week&week=2030-12-01").text
    assert "2030년 12월 01일" in week


def test_task_channel_has_no_events():
    channel, _, lead, kim, _, _, _ = setup_channel()
    page = browser(lead)
    opened = page.get(f"/channels/{channel.id}").text
    assert "+ 할 일" in opened and "+ 일정" not in opened and "/events/new" not in opened
    assert page.get(f"/channels/{channel.id}/events/new").status_code == 404
    make_event(page, title="개인 회의", attendees=[kim])
    month = page.get(f"/channels/{channel.id}?view=calendar&month=2030-12").text
    assert "개인 회의" not in month and 'class="calendar-item event"' not in month


def test_schedule_menu_and_popup_form():
    page = browser(add_user("팀장"))
    home = page.get("/schedule").text
    assert 'href="/schedule"' in home and 'aria-current="page"' in home
    # 왼쪽 메뉴 없이 할 일 채널처럼 아래에 + 일정 추가 단추 하나를 둔다.
    assert home.count("+ 일정 추가") == 1 and 'class="notice row"' in home
    assert "mail-sidebar" not in home
    assert 'href="/schedule"' in page.get("/more").text
    popup = {"HX-Request": "true", "HX-Target": "task-modal-body"}
    form = page.get("/schedule/new", headers=popup).text
    assert "<html" not in form and "새 일정" in form and 'hx-post="/schedule"' in form
    # 일정 달력에서 올리면 달력을 다시 그린다.
    headers = {
        "X-CSRF-Token": page.token,
        "HX-Request": "true",
        "HX-Current-URL": "http://testserver/schedule",
    }
    data = {"title": "팝업 회의", "start_date": "2030-12-02", "start_time": "10:00"}
    made = page.http.post("/schedule", headers=headers, data=data)
    assert made.status_code == 200 and made.headers["HX-Refresh"] == "true"


def test_search_finds_only_events_i_can_see():
    lead, kim, outsider = add_user("팀장"), add_user("김"), add_user("외부인")
    event = created_id(make_event(browser(lead), title="부스 현장 점검", attendees=[kim]))
    found = browser(kim).get("/search?q=부스").text
    assert "부스 현장 점검" in found and f'href="/schedule/{event}"' in found
    assert "부스 현장 점검" not in browser(outsider).get("/search?q=부스").text


def test_header_has_theme_toggle_on_every_page():
    """오른쪽 위 이름 옆에서 밝게·어둡게를 바꾼다. 전체 화면의 세 가지 고르기도 그대로다."""
    page = browser(add_user("팀장"))
    for url in ("/", "/schedule", "/more"):
        html = page.get(url).text
        header = html.split('class="user-bar"')[1].split("</header>")[0]
        assert "data-theme-toggle" in header and header.index("theme-toggle") < header.index(
            "user-chip"
        )
    assert 'data-theme-choice="system"' in page.get("/more").text
