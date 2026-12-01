"""시스템 건의(suggest_channel.md) 1단계.

올리기, 목록, 건의 화면, 쓰레드, 볼 수 있는 사람, 건의 관리자 지정, 메뉴.
"""

import io
import re

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models import (
    Attachment,
    AuditLog,
    Channel,
    Suggestion,
    SuggestionMember,
    SuggestManager,
    WorkspaceGroup,
)
from tests.conftest import FULL, add_user, browser, grant, run


def submit(author, *, title="회의실 예약 개선", body="예약 화면이 느립니다.", files=()):
    return author.post(
        "/suggest",
        data={"title": title, "body": body},
        files=[("files", (name, io.BytesIO(content))) for name, content in files] or None,
    )


def suggestion_id(response) -> int:
    assert response.status_code == 200, response.text
    return int(re.search(r"/suggest/(\d+)", response.headers["HX-Redirect"]).group(1))


def designate(*users) -> None:
    async def save():
        async with SessionLocal() as session:
            session.add_all(SuggestManager(user_id=user.id, added_by=user.id) for user in users)
            await session.commit()

    run(save())


def set_status(post_id: int, status: str) -> None:
    async def save():
        async with SessionLocal() as session:
            await session.execute(
                update(Suggestion).where(Suggestion.post_id == post_id).values(status=status)
            )
            await session.commit()

    run(save())


def add_member(post_id: int, user) -> None:
    async def save():
        async with SessionLocal() as session:
            session.add(SuggestionMember(post_id=post_id, user_id=user.id, role="added"))
            await session.commit()

    run(save())


async def _channel() -> Channel:
    async with SessionLocal() as session:
        return await session.scalar(select(Channel).where(Channel.type == "suggest"))


def test_submit_creates_system_channel_and_author_member() -> None:
    kim = add_user("김")
    post_id = suggestion_id(submit(browser(kim)))

    async def load():
        async with SessionLocal() as session:
            row = await session.get(Suggestion, post_id)
            member = await session.get(SuggestionMember, (post_id, kim.id))
            channel = await session.scalar(select(Channel).where(Channel.type == "suggest"))
            group = await session.get(WorkspaceGroup, channel.group_id)
            return row.status, member.role, group.is_system

    assert run(load()) == ("registered", "author", True)
    page = browser(kim).get(f"/suggest/{post_id}")
    assert page.status_code == 200
    assert "회의실 예약 개선" in page.text and "예약 화면이 느립니다." in page.text
    assert "등록" in page.text
    assert "회의실 예약 개선" in browser(kim).get("/suggest").text
    # 두 번째 건의는 같은 채널에 들어간다.
    suggestion_id(submit(browser(kim), title="두 번째"))

    async def channels():
        async with SessionLocal() as session:
            return len(
                list(await session.scalars(select(Channel).where(Channel.type == "suggest")))
            )

    assert run(channels()) == 1


def test_title_required() -> None:
    kim = add_user("김")
    assert submit(browser(kim), title="  ").status_code == 400


def test_only_members_and_managers_see_suggestion() -> None:
    kim, lee, other, manager, admin = (
        add_user(name) for name in ("김", "이", "남", "관리", "admin")
    )
    designate(manager)
    post_id = suggestion_id(submit(browser(kim), files=[("a.txt", b"secret")]))
    add_member(post_id, lee)

    async def attachment_id():
        async with SessionLocal() as session:
            return await session.scalar(select(Attachment.id).where(Attachment.post_id == post_id))

    file_id = run(attachment_id())
    for viewer in (kim, lee, manager, admin):
        assert browser(viewer).get(f"/suggest/{post_id}").status_code == 200, viewer.name
        assert browser(viewer).get(f"/attachments/{file_id}").status_code == 200, viewer.name
        assert "회의실 예약 개선" in browser(viewer).get("/suggest?status=all").text
    # 건의 채널과 시스템 그룹에 권한을 주어도 참여자나 관리자가 아니면 볼 수 없다.
    channel = run(_channel())
    grant(channel, other, **FULL)
    grant(channel.group, other, **FULL)
    outsider = browser(other)
    assert outsider.get(f"/suggest/{post_id}").status_code == 404
    assert outsider.get(f"/posts/{post_id}").status_code == 404
    assert outsider.get(f"/attachments/{file_id}").status_code == 404
    assert outsider.get(f"/channels/{channel.id}").status_code == 404
    assert "회의실 예약 개선" not in outsider.get("/suggest").text
    assert "회의실 예약 개선" not in outsider.get("/suggest?status=all").text
    assert "찾은 글이 없습니다" in outsider.get("/search?q=회의실").text
    assert (
        outsider.post(f"/suggest/{post_id}/replies", data={"body": "끼어들기"}).status_code == 404
    )
    # 시스템 그룹은 메뉴에 나오지 않는다.
    assert f"/channels/{channel.id}" not in browser(manager).get("/").text


def test_post_page_redirects_to_suggest_screen() -> None:
    kim = add_user("김")
    post_id = suggestion_id(submit(browser(kim)))
    response = browser(kim).get(f"/posts/{post_id}")
    assert response.status_code == 303
    assert response.headers["location"] == f"/suggest/{post_id}"


def test_general_post_routes_are_blocked() -> None:
    kim = add_user("김")
    me = browser(kim)
    post_id = suggestion_id(submit(me))
    assert me.post(f"/posts/{post_id}/replies", data={"body": "답"}).status_code == 409
    assert me.get(f"/posts/{post_id}/thread").status_code == 409
    assert me.post(f"/posts/{post_id}/reactions", data={"emoji": "👍"}).status_code == 409
    assert me.post(f"/posts/{post_id}/delete").status_code in (404, 405, 409)


def test_thread_between_author_member_and_manager() -> None:
    kim, lee, manager = (add_user(name) for name in ("김", "이", "관리"))
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    add_member(post_id, lee)
    for person, text in (
        (manager, "확인했습니다."),
        (lee, "저도 같은 문제가 있어요."),
        (kim, "감사합니다."),
    ):
        response = browser(person).post(f"/suggest/{post_id}/replies", data={"body": text})
        assert response.status_code == 200, response.text
    page = browser(kim).get(f"/suggest/{post_id}/thread").text
    assert page.index("확인했습니다.") < page.index("저도 같은 문제가") < page.index("감사합니다.")
    assert "건의 관리자" in page
    assert "답글 3" in browser(manager).get("/suggest").text
    assert browser(kim).post(f"/suggest/{post_id}/replies", data={"body": " "}).status_code == 400


def test_no_reply_after_done() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    set_status(post_id, "done")
    for person in (kim, manager):
        response = browser(person).post(f"/suggest/{post_id}/replies", data={"body": "더"})
        assert response.status_code == 409
    page = browser(kim).get(f"/suggest/{post_id}/thread").text
    assert "완료된 건의에는 답글을 쓸 수 없습니다." in page
    # 기본 목록은 완료가 아닌 건의만 보여 주고, 내 건의 목록에는 그대로 있다.
    assert "회의실 예약 개선" not in browser(manager).get("/suggest").text
    assert "회의실 예약 개선" in browser(manager).get("/suggest?status=done").text
    assert "회의실 예약 개선" in browser(kim).get("/suggest").text


def test_unread_marks() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    assert "mail-row unread" not in browser(kim).get("/suggest").text
    assert "mail-row unread" in browser(manager).get("/suggest").text
    browser(manager).get(f"/suggest/{post_id}/thread")
    assert "mail-row unread" not in browser(manager).get("/suggest").text
    browser(manager).post(f"/suggest/{post_id}/replies", data={"body": "확인"})
    assert "mail-row unread" not in browser(manager).get("/suggest").text
    assert "mail-row unread" in browser(kim).get("/suggest").text


def test_manager_list_filters_and_search() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    first = suggestion_id(submit(browser(kim), title="알림 소리"))
    suggestion_id(submit(browser(kim), title="검색 속도"))
    set_status(first, "accepted")
    me = browser(manager)
    assert "알림 소리" in me.get("/suggest?status=accepted").text
    assert "검색 속도" not in me.get("/suggest?status=accepted").text
    assert "검색 속도" in me.get("/suggest?status=registered").text
    found = me.get("/suggest?status=all&q=속도").text
    assert "검색 속도" in found and "알림 소리" not in found


def test_designating_managers() -> None:
    admin, kim, lee, gone = (add_user(name) for name in ("admin", "김", "이", "퇴사"))
    post_id = suggestion_id(submit(browser(lee)))
    assert browser(kim).get(f"/suggest/{post_id}").status_code == 404
    assert browser(kim).get("/admin/suggest-managers").status_code == 403
    assert (
        browser(kim).post("/admin/suggest-managers", data={"people": [kim.id]}).status_code == 403
    )

    boss = browser(admin)
    assert boss.get("/admin/suggest-managers").status_code == 200
    # 시스템 관리자 자신은 이미 관리자라 행을 만들지 않는다.
    response = boss.post("/admin/suggest-managers", data={"people": [kim.id, admin.id]})
    assert response.status_code == 200, response.text
    assert "김" in boss.get("/admin/suggest-managers").text
    assert browser(kim).get(f"/suggest/{post_id}").status_code == 200

    async def deactivate():
        from app.models import User

        async with SessionLocal() as session:
            (await session.get(User, gone.id)).status = "inactive"
            await session.commit()

    run(deactivate())
    assert boss.post("/admin/suggest-managers", data={"people": [gone.id]}).status_code == 400

    assert boss.post(f"/admin/suggest-managers/{kim.id}/delete").status_code == 200
    assert browser(kim).get(f"/suggest/{post_id}").status_code == 404

    async def audit():
        async with SessionLocal() as session:
            rows = await session.scalars(select(AuditLog).order_by(AuditLog.id))
            return [(row.action, row.target_id) for row in rows]

    assert run(audit()) == [
        ("suggest.manager_add", kim.id),
        ("suggest.manager_remove", kim.id),
    ]


def test_menu_entries() -> None:
    kim, admin = add_user("김"), add_user("admin")
    home = browser(kim).get("/").text
    rail = home.split('class="rail-tabs"', 1)[1].split("</nav>", 1)[0]
    assert 'href="/suggest"' in rail
    tabbar = home.split('class="tabbar"', 1)[1] if 'class="tabbar"' in home else ""
    assert 'href="/suggest"' not in tabbar
    assert 'href="/suggest"' in browser(kim).get("/more").text
    assert "/admin/suggest-managers" not in browser(kim).get("/more").text
    assert "/admin/suggest-managers" in browser(admin).get("/more").text


def test_conversation_opens_in_thread_pane() -> None:
    kim, manager, other = add_user("김"), add_user("관리"), add_user("남")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    page = browser(kim).get(f"/suggest/{post_id}").text
    # 본문 화면에는 쓰레드 창과 자동으로 여는 주소가 있고, 대화 목록은 없다.
    assert 'id="thread"' in page and f'data-auto-thread="/suggest/{post_id}/thread"' in page
    assert "thread-list" not in page
    # 답글은 쓰레드 창 목록 끝에 붙일 카드 한 개로 돌아온다.
    response = browser(manager).post(f"/suggest/{post_id}/replies", data={"body": "**확인**"})
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<article id="post-')
    assert "<strong>확인</strong>" in response.text and "건의 관리자" in response.text
    pane = browser(kim).get(f"/suggest/{post_id}/thread").text
    assert 'hx-target="#thread-list"' in pane and "확인" in pane
    assert "답글 1" in browser(kim).get(f"/suggest/{post_id}").text
    assert browser(other).get(f"/suggest/{post_id}/thread").status_code == 404


# 2단계: 상태, 완료 결과, 되돌리기, 인원, 고치기·지우기 --------------------------------------


def status(person, post_id, action, expected, **extra):
    return browser(person).post(
        f"/suggest/{post_id}/status", data={"action": action, "expected": expected, **extra}
    )


def load_status(post_id: int) -> Suggestion:
    async def load():
        async with SessionLocal() as session:
            return await session.get(Suggestion, post_id)

    return run(load())


def audit_rows(action: str) -> list[dict]:
    async def load():
        async with SessionLocal() as session:
            rows = await session.scalars(
                select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)
            )
            return [row.detail for row in rows]

    return run(load())


def test_status_flow_and_audit() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    assert status(manager, post_id, "advance", "registered").status_code == 200
    assert load_status(post_id).status == "accepted"
    assert status(manager, post_id, "advance", "accepted").status_code == 200
    assert load_status(post_id).status == "confirmed"
    # 확정 다음은 결과를 고르는 완료뿐이다.
    assert status(manager, post_id, "advance", "confirmed").status_code == 409
    response = status(manager, post_id, "complete", "confirmed", result="improve", note="반영함")
    assert response.status_code == 200, response.text
    row = load_status(post_id)
    assert (row.status, row.result, row.result_note, row.done_from) == (
        "done",
        "improve",
        "반영함",
        "confirmed",
    )
    # 완료 결과가 쓰레드에 남고 대화가 닫힌다.
    pane = browser(kim).get(f"/suggest/{post_id}/thread").text
    assert "기능 개선" in pane and "반영함" in pane
    assert "완료된 건의에는 답글을 쓸 수 없습니다." in pane
    assert [
        (row["before"], row["after"], row["result"]) for row in audit_rows("suggest.status")
    ] == [
        ("registered", "accepted", None),
        ("accepted", "confirmed", None),
        ("confirmed", "done", "improve"),
    ]


def test_complete_from_accepted_and_revert_to_done_from() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    status(manager, post_id, "advance", "registered")
    assert status(manager, post_id, "complete", "accepted", result="explain").status_code == 200
    assert status(manager, post_id, "revert", "done").status_code == 200
    row = load_status(post_id)
    assert (row.status, row.result, row.done_from) == ("accepted", None, None)
    # 대화가 다시 열린다.
    assert browser(kim).post(f"/suggest/{post_id}/replies", data={"body": "더"}).status_code == 200
    assert status(manager, post_id, "revert", "accepted").status_code == 200
    assert load_status(post_id).status == "registered"
    assert status(manager, post_id, "revert", "registered").status_code == 409


def test_complete_rules() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    # 등록에서는 '중복'과 '기타'만 되고, 기타는 내용이 있어야 한다.
    for result in ("explain", "improve", "separate"):
        assert status(manager, post_id, "complete", "registered", result=result).status_code == 409
    assert status(manager, post_id, "complete", "registered", result="other").status_code == 409
    response = status(manager, post_id, "complete", "registered", result="other", note="문의 안내")
    assert response.status_code == 200, response.text
    assert status(manager, post_id, "revert", "done").status_code == 200
    assert status(manager, post_id, "complete", "registered", result="improve").status_code == 409
    assert status(manager, post_id, "complete", "registered").status_code == 409
    assert status(manager, post_id, "complete", "registered", result="duplicate").status_code == 200
    assert load_status(post_id).done_from == "registered"
    assert status(manager, post_id, "revert", "done").status_code == 200
    assert load_status(post_id).status == "registered"
    status(manager, post_id, "advance", "registered")
    # 기타는 내용이 있어야 한다.
    assert status(manager, post_id, "complete", "accepted", result="other").status_code == 409
    assert (
        status(manager, post_id, "complete", "accepted", result="other", note="  ").status_code
        == 409
    )
    assert (
        status(manager, post_id, "complete", "accepted", result="other", note="문의").status_code
        == 200
    )


def test_status_needs_manager_and_current_state() -> None:
    kim, lee, manager = add_user("김"), add_user("이"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    add_member(post_id, lee)
    for person in (kim, lee):
        assert status(person, post_id, "advance", "registered").status_code == 403
    # 화면을 연 뒤 다른 관리자가 먼저 바꿨으면 막는다.
    assert status(manager, post_id, "advance", "registered").status_code == 200
    assert status(manager, post_id, "advance", "registered").status_code == 409
    assert load_status(post_id).status == "accepted"


def test_members_added_and_removed_by_manager_only() -> None:
    kim, lee, park, manager, gone = (add_user(name) for name in ("김", "이", "박", "관리", "퇴사"))
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    # 등록자도 추가된 사람도 인원을 바꿀 수 없다.
    assert (
        browser(kim).post(f"/suggest/{post_id}/members", data={"people": [lee.id]}).status_code
        == 403
    )
    assert browser(kim).get(f"/suggest/{post_id}/people").status_code == 403
    boss = browser(manager)
    assert boss.post(f"/suggest/{post_id}/members", data={"people": [lee.id]}).status_code == 200
    assert browser(lee).get(f"/suggest/{post_id}").status_code == 200
    assert (
        browser(lee).post(f"/suggest/{post_id}/members", data={"people": [park.id]}).status_code
        == 403
    )
    # 후보에는 이미 참여자인 사람이 나오지 않는다.
    names = {row["name"] for row in boss.get(f"/suggest/{post_id}/people").json()}
    assert "박" in names and "김" not in names and "이" not in names

    async def deactivate():
        from app.models import User

        async with SessionLocal() as session:
            (await session.get(User, gone.id)).status = "inactive"
            await session.commit()

    run(deactivate())
    assert boss.post(f"/suggest/{post_id}/members", data={"people": [gone.id]}).status_code == 400
    # 등록자는 뺄 수 없고, 추가된 사람은 빼면 더 이상 볼 수 없다.
    assert boss.post(f"/suggest/{post_id}/members/{kim.id}/delete").status_code == 409
    assert browser(lee).post(f"/suggest/{post_id}/members/{lee.id}/delete").status_code == 403
    assert boss.post(f"/suggest/{post_id}/members/{lee.id}/delete").status_code == 200
    assert browser(lee).get(f"/suggest/{post_id}").status_code == 404
    assert [row["user_id"] for row in audit_rows("suggest.member_add")] == [lee.id]
    assert [row["user_id"] for row in audit_rows("suggest.member_remove")] == [lee.id]


def test_author_edits_until_confirmed() -> None:
    kim, lee, manager = add_user("김"), add_user("이"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    add_member(post_id, lee)
    me = browser(kim)
    assert me.get(f"/suggest/{post_id}/edit").status_code == 200
    assert (
        browser(lee)
        .post(f"/suggest/{post_id}/edit", data={"title": "남", "body": "남"})
        .status_code
        == 403
    )
    assert browser(manager).get(f"/suggest/{post_id}/edit").status_code == 403
    assert (
        me.post(
            f"/suggest/{post_id}/edit", data={"title": "고친 제목", "body": "고친 본문"}
        ).status_code
        == 200
    )
    status(manager, post_id, "advance", "registered")
    assert (
        me.post(f"/suggest/{post_id}/edit", data={"title": "접수 뒤", "body": "본문"}).status_code
        == 200
    )
    page = me.get(f"/suggest/{post_id}").text
    assert "접수 뒤" in page and "고침" in page
    status(manager, post_id, "advance", "accepted")
    assert (
        me.post(f"/suggest/{post_id}/edit", data={"title": "확정 뒤", "body": "본문"}).status_code
        == 409
    )
    assert me.get(f"/suggest/{post_id}/edit").status_code == 409
    assert "확정 뒤" not in me.get(f"/suggest/{post_id}").text

    async def revisions():
        from app.models import PostRevision

        async with SessionLocal() as session:
            rows = await session.scalars(
                select(PostRevision.title).where(PostRevision.post_id == post_id)
            )
            return list(rows)

    assert run(revisions()) == ["회의실 예약 개선", "고친 제목"]


def test_author_deletes_until_accepted() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    first = suggestion_id(submit(browser(kim), title="첫째"))
    second = suggestion_id(submit(browser(kim), title="둘째"))
    assert browser(manager).post(f"/suggest/{first}/delete").status_code == 403
    assert browser(kim).post(f"/suggest/{first}/delete").status_code == 200
    assert browser(kim).get(f"/suggest/{first}").status_code == 404
    assert "첫째" not in browser(manager).get("/suggest?status=all").text
    status(manager, second, "advance", "registered")
    assert browser(kim).post(f"/suggest/{second}/delete").status_code == 409


def test_reply_edit_and_delete_until_done() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    mine = post_id_of(browser(kim).post(f"/suggest/{post_id}/replies", data={"body": "처음"}))
    theirs = post_id_of(browser(manager).post(f"/suggest/{post_id}/replies", data={"body": "답"}))
    assert (
        browser(kim).post(f"/suggest/replies/{theirs}/edit", data={"body": "남의 것"}).status_code
        == 403
    )
    response = browser(kim).post(f"/suggest/replies/{mine}/edit", data={"body": "고침"})
    assert response.status_code == 200 and "고침" in response.text and "수정됨" in response.text
    assert browser(kim).post(f"/suggest/replies/{mine}/delete").status_code == 200
    assert "고침" not in browser(kim).get(f"/suggest/{post_id}/thread").text
    status(manager, post_id, "complete", "registered", result="duplicate")
    assert (
        browser(manager).post(f"/suggest/replies/{theirs}/edit", data={"body": "x"}).status_code
        == 409
    )
    assert browser(manager).post(f"/suggest/replies/{theirs}/delete").status_code == 409


def post_id_of(response) -> int:
    assert response.status_code == 200, response.text
    return int(re.search(r'id="post-(\d+)"', response.text).group(1))


def test_manager_controls_shown_only_to_managers() -> None:
    kim, manager = add_user("김"), add_user("관리")
    designate(manager)
    post_id = suggestion_id(submit(browser(kim)))
    author_page = browser(kim).get(f"/suggest/{post_id}").text
    assert "/status" not in author_page and "고치기" in author_page and "지우기" in author_page
    manager_page = browser(manager).get(f"/suggest/{post_id}").text
    assert "/status" in manager_page and "접수" in manager_page and "인원 추가" in manager_page
    assert f"/suggest/{post_id}/edit" not in manager_page


# 3단계: 배지와 실시간, 검색 --------------------------------------------------------------------


def counts(user):
    from app.services.delivery import count_state

    return run(count_state(user.id))


def test_unread_badge_counts_and_activity() -> None:
    kim, lee, manager, other = (add_user(name) for name in ("김", "이", "관리", "남"))
    designate(manager)
    assert counts(manager).suggest == 0
    post_id = suggestion_id(submit(browser(kim)))
    # 새 건의는 관리자에게 안 읽음이고, 올린 사람과 무관한 사람에게는 아니다.
    assert (counts(manager).suggest, counts(kim).suggest, counts(other).suggest) == (1, 0, 0)
    before = counts(kim).suggest_activity
    browser(manager).get(f"/suggest/{post_id}/thread")
    assert counts(manager).suggest == 0
    browser(manager).post(f"/suggest/{post_id}/replies", data={"body": "확인"})
    assert counts(kim).suggest == 1
    assert counts(kim).suggest_activity != before
    browser(kim).get(f"/suggest/{post_id}/thread")
    assert counts(kim).suggest == 0
    # 상태 변경, 인원 추가도 화면을 새로 그리도록 표시가 바뀐다. 무관한 사람의 표시는 그대로다.
    outsider = counts(other).suggest_activity
    marker = counts(kim).suggest_activity
    status(manager, post_id, "advance", "registered")
    assert counts(kim).suggest_activity != marker
    browser(manager).post(f"/suggest/{post_id}/members", data={"people": [lee.id]})
    assert counts(lee).suggest == 1
    assert counts(other).suggest_activity == outsider


def test_badges_in_menu() -> None:
    kim = add_user("김")
    home = browser(kim).get("/").text
    assert "js-suggest-count" in home.split('class="rail-tabs"', 1)[1]
    assert "js-suggest-count" in browser(kim).get("/more").text


def test_search_includes_visible_suggestions_only() -> None:
    kim, lee, manager, other = (add_user(name) for name in ("김", "이", "관리", "남"))
    designate(manager)
    post_id = suggestion_id(submit(browser(kim), title="출장비 정산 화면", body="정산 버튼"))
    browser(manager).post(f"/suggest/{post_id}/replies", data={"body": "정산 담당 확인 중"})
    for person in (kim, manager):
        page = browser(person).get("/search?q=정산").text
        assert f"/suggest/{post_id}" in page, person.name
        assert "정산 담당 확인 중" in page
    for person in (lee, other):
        assert f"/suggest/{post_id}" not in browser(person).get("/search?q=정산").text
    browser(manager).post(f"/suggest/{post_id}/members", data={"people": [lee.id]})
    assert f"/suggest/{post_id}" in browser(lee).get("/search?q=정산").text
    # 지운 건의는 답글까지 나오지 않는다.
    suggestion_id(submit(browser(kim), title="지울 건의", body="정산 임시"))
    removed = suggestion_id(submit(browser(kim), title="지울 건의2", body="삭제용"))
    browser(kim).post(f"/suggest/{removed}/delete")
    assert f"/suggest/{removed}" not in browser(manager).get("/search?q=삭제용").text


def test_detail_shows_reply_count_beside_title() -> None:
    kim = add_user("김")
    post_id = suggestion_id(submit(browser(kim)))
    page = browser(kim).get(f"/suggest/{post_id}").text
    assert "답글 0" in page and ">대화" not in page
