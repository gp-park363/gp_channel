"""메일(mail_channel.md) 1단계.

쓰기, 보내기, 임시저장, 보관함, 권한, 수신 확인, 확인 요청, 휴지통.
"""

import io
import json
import re

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Attachment, Channel, Mail, MailBox, MentionAck, WorkspaceGroup
from app.services.delivery import count_state
from tests.conftest import (
    FULL,
    add_department,
    add_user,
    browser,
    grant,
    join,
    run,
)


def send(sender, *, to=(), cc=(), ack=(), title="안건", body="본문", files=(), **extra):
    data = {
        "title": title,
        "body": body,
        "to": [f"u:{user.id}" for user in to],
        "cc": [f"u:{user.id}" for user in cc],
        "ack": [f"u:{user.id}" for user in ack],
        "action": "send",
        **extra,
    }
    return sender.post(
        "/mail",
        data=data,
        files=[("files", (name, io.BytesIO(content))) for name, content in files] or None,
    )


def mail_id(response) -> int:
    return int(re.search(r"/mail/(\d+)", response.headers["HX-Redirect"]).group(1))


def boxes(post_id: int) -> dict[int, MailBox]:
    async def load():
        async with SessionLocal() as session:
            rows = await session.scalars(select(MailBox).where(MailBox.post_id == post_id))
            return {row.user_id: row for row in rows}

    return run(load())


def test_send_to_people_and_department() -> None:
    sender, kim, lee, park, gone = (add_user(name) for name in ("보냄", "김", "이", "박", "퇴사"))
    sales = add_department("영업")
    team = add_department("영업1팀", sales)
    join(lee, team)
    join(sender, team)
    join(gone, team)
    run(_deactivate(gone))
    response = browser(sender).post(
        "/mail",
        data={
            "title": "판매 계획",
            "body": "검토 부탁드립니다.",
            "to": [f"u:{kim.id}", f"d:{sales.id}"],
            "cc": [f"u:{kim.id}", f"u:{park.id}"],
            "action": "send",
        },
    )
    assert response.status_code == 200, response.text
    post_id = mail_id(response)
    rows = boxes(post_id)
    # 하위 소속까지 펼치고, 보낸 사람과 비활성 사용자는 빼고, 받는 사람이 참조보다 먼저다.
    assert {user_id: row.role for user_id, row in rows.items()} == {
        sender.id: "from",
        kim.id: "to",
        lee.id: "to",
        park.id: "cc",
    }
    inbox = browser(lee).get("/mail")
    assert "판매 계획" in inbox.text and "mail-row unread" in inbox.text
    assert "판매 계획" in browser(sender).get("/mail/sent").text
    assert "판매 계획" not in browser(sender).get("/mail").text


async def _deactivate(user) -> None:
    from app.models import User

    async with SessionLocal() as session:
        row = await session.get(User, user.id)
        row.status = "inactive"
        await session.commit()


def test_only_participants_see_mail_and_attachments() -> None:
    sender, kim, other, admin = (add_user(name) for name in ("보냄", "김", "남", "admin"))
    post_id = mail_id(send(browser(sender), to=[kim], files=[("a.txt", b"secret")]))

    async def attachment_id():
        async with SessionLocal() as session:
            return await session.scalar(select(Attachment.id).where(Attachment.post_id == post_id))

    file_id = run(attachment_id())
    assert browser(kim).get(f"/mail/{post_id}").status_code == 200
    assert browser(kim).get(f"/attachments/{file_id}").status_code == 200
    # 메일 채널과 시스템 그룹에 권한을 주어도 참여자가 아니면 볼 수 없다.
    channel = run(_mail_channel())
    grant(channel, other, **FULL)
    grant(channel.group, admin, **FULL)
    for outsider in (browser(other), browser(admin)):
        assert outsider.get(f"/mail/{post_id}").status_code == 404
        assert outsider.get(f"/posts/{post_id}").status_code == 404
        assert outsider.get(f"/attachments/{file_id}").status_code == 404
        assert outsider.get(f"/channels/{channel.id}").status_code == 404
        assert "안건" not in outsider.get("/mail").text
        assert "찾은 글이 없습니다" in outsider.get("/search?q=안건").text
    # 글 화면으로 들어오면 메일 화면으로 보낸다.
    assert browser(kim).get(f"/posts/{post_id}").headers["location"] == f"/mail/{post_id}"


async def _mail_channel() -> Channel:
    async with SessionLocal() as session:
        channel = await session.scalar(select(Channel).where(Channel.type == "mail"))
        await session.refresh(channel, ["group"])
        return channel


def test_system_group_is_hidden_from_admin_and_navigation() -> None:
    sender, kim = add_user("admin"), add_user("김")
    send(browser(sender), to=[kim])
    channel = run(_mail_channel())
    assert channel.group.is_system
    admin = browser(sender)
    assert f"/admin/groups/{channel.group_id}" not in admin.get("/admin/groups").text
    assert admin.get(f"/admin/groups/{channel.group_id}").status_code == 404
    assert (
        admin.post(f"/admin/groups/{channel.group_id}/managers", data={"user_id": kim.id})
    ).status_code == 404
    assert f'href="/channels/{channel.id}"' not in browser(kim).get("/").text


def test_send_requires_title_and_recipient() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    signed_in = browser(sender)
    assert send(signed_in, to=[kim], title=" ").status_code == 400
    assert send(signed_in, to=[]).status_code == 400
    assert send(signed_in, to=[], cc=[kim]).status_code == 400
    bad = signed_in.post("/mail", data={"title": "x", "to": ["x:1"], "action": "send"})
    assert bad.status_code == 400
    assert send(signed_in, to=[add_user("퇴사", status="inactive")]).status_code == 400


def test_draft_is_private_until_sent() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    signed_in = browser(sender)
    saved = signed_in.post("/mail", data={"title": "초안", "body": "1", "action": "draft"})
    assert saved.headers["HX-Redirect"] == "/mail/drafts"
    drafts = signed_in.get("/mail/drafts").text
    draft_id = int(re.search(r"/mail/new\?draft=(\d+)", drafts).group(1))
    assert "초안" in drafts
    # 받는 사람을 넣어 다시 임시저장해도 받는 사람에게는 보이지 않는다.
    signed_in.post(
        "/mail",
        data={"title": "초안2", "to": [f"u:{kim.id}"], "action": "draft", "draft_id": draft_id},
    )
    assert browser(kim).get(f"/mail/{draft_id}").status_code == 404
    assert "초안2" not in browser(kim).get("/mail").text
    form = signed_in.get(f"/mail/new?draft={draft_id}").text
    assert "초안2" in form and f"u:{kim.id}" in form
    assert browser(kim).get(f"/mail/new?draft={draft_id}").status_code == 404
    sent = signed_in.post(
        "/mail",
        data={"title": "완성본", "to": [f"u:{kim.id}"], "action": "send", "draft_id": draft_id},
    )
    assert mail_id(sent) == draft_id
    assert browser(kim).get(f"/mail/{draft_id}").status_code == 200
    assert "완성본" not in signed_in.get("/mail/drafts").text
    # 보낸 뒤에는 임시저장으로 고칠 수 없다.
    again = signed_in.post("/mail", data={"title": "x", "action": "draft", "draft_id": draft_id})
    assert again.status_code == 409


def test_draft_delete() -> None:
    sender = add_user("보냄")
    signed_in = browser(sender)
    signed_in.post("/mail", data={"title": "지울 초안", "action": "draft"})
    draft_id = int(re.search(r"draft=(\d+)", signed_in.get("/mail/drafts").text).group(1))
    assert browser(add_user("남")).post(f"/mail/drafts/{draft_id}/delete").status_code == 404
    assert signed_in.post(f"/mail/drafts/{draft_id}/delete").status_code == 200
    assert "지울 초안" not in signed_in.get("/mail/drafts").text


def test_read_receipt_is_shown_only_to_sender() -> None:
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    post_id = mail_id(send(browser(sender), to=[kim], cc=[lee]))
    assert boxes(post_id)[kim.id].opened_at is None
    page = browser(kim).get(f"/mail/{post_id}").text
    assert "수신 확인" not in page and "열람" not in page
    rows = boxes(post_id)
    assert rows[kim.id].opened_at is not None and rows[lee.id].opened_at is None
    sender_page = browser(sender).get(f"/mail/{post_id}").text
    assert "수신 확인 1/2" in sender_page
    assert "mail-row unread" not in browser(kim).get("/mail").text
    # 보낸 사람이 열어도 수신 확인은 생기지 않는다.
    assert boxes(post_id)[sender.id].opened_at is None


def test_ack_request() -> None:
    sender, kim, lee, park = (add_user(name) for name in ("보냄", "김", "이", "박"))
    post_id = mail_id(send(browser(sender), to=[kim, lee], ack=[lee, park], ack_all_to="true"))

    async def acks():
        async with SessionLocal() as session:
            rows = await session.scalars(select(MentionAck).where(MentionAck.post_id == post_id))
            return {row.user_id: row.acked_at for row in rows}

    # 받는 사람 모두에게 요청하고, 수신자가 아닌 사람은 뺀다.
    assert set(run(acks())) == {kim.id, lee.id}
    kim_browser = browser(kim)
    assert "메일" in kim_browser.get("/todo").text
    assert "읽음 확인" in kim_browser.get(f"/mail/{post_id}").text
    assert "확인 요청" in kim_browser.get("/mail?ack=true").text
    assert kim_browser.post(f"/mail/{post_id}/ack").status_code == 200
    assert run(acks())[kim.id] is not None
    assert "mail-row" not in kim_browser.get("/mail?ack=true").text
    sender_page = browser(sender).get(f"/mail/{post_id}").text
    assert "읽음 확인 1/2" in sender_page
    assert "읽음 확인 1/2" not in browser(lee).get(f"/mail/{post_id}").text


def test_trash_only_changes_my_box() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim], title="정리할 메일"))
    kim_browser = browser(kim)
    assert kim_browser.post(f"/mail/{post_id}/trash").headers["HX-Redirect"] == "/mail/trash"
    assert "정리할 메일" not in kim_browser.get("/mail").text
    assert "정리할 메일" in kim_browser.get("/mail/trash").text
    assert "정리할 메일" in browser(sender).get("/mail/sent").text
    assert kim_browser.get(f"/mail/{post_id}").status_code == 200
    assert kim_browser.post(f"/mail/{post_id}/restore").status_code == 200
    assert "정리할 메일" in kim_browser.get("/mail").text
    assert "정리할 메일" not in kim_browser.get("/mail/trash").text
    assert browser(add_user("남")).post(f"/mail/{post_id}/trash").status_code == 404


def test_search_people_and_departments() -> None:
    sender = add_user("보냄")
    add_user("김영업")
    team = add_department("영업팀")
    join(add_user("이"), team)
    rows = browser(sender).get("/mail/people?q=영업").json()
    assert {"id": f"d:{team.id}", "name": "@영업팀", "department": "소속 1명"} in rows
    assert any(row["name"] == "김영업" and row["id"].startswith("u:") for row in rows)
    assert all(
        row["id"] != f"u:{sender.id}" for row in browser(sender).get("/mail/people?q=보").json()
    )


def test_unread_count_and_mailbox_numbers() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    first = mail_id(send(browser(sender), to=[kim], title="하나"))
    send(browser(sender), to=[kim], title="둘")
    assert run(count_state(kim.id)).mail == 2
    assert run(count_state(sender.id)).mail == 0
    browser(kim).get(f"/mail/{first}")
    assert run(count_state(kim.id)).mail == 1
    tabs = browser(kim).get("/mail").text
    assert re.search(r"받은 메일함 <span class=\"muted\">1</span>", tabs)


def test_mail_rows_and_group_are_created_once() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    send(browser(sender), to=[kim])
    send(browser(kim), to=[sender])

    async def counts():
        async with SessionLocal() as session:
            channels = list(await session.scalars(select(Channel).where(Channel.type == "mail")))
            groups = list(
                await session.scalars(select(WorkspaceGroup).where(WorkspaceGroup.is_system))
            )
            mails = list(await session.scalars(select(Mail)))
            return len(channels), len(groups), len(mails)

    assert run(counts()) == (1, 1, 2)


def test_count_stream_sends_mail_count() -> None:
    import asyncio

    from app.routers.events import count_stream
    from app.services.realtime import hub

    sender, kim = add_user("보냄"), add_user("김")
    send(browser(sender), to=[kim])

    async def scenario() -> list[str]:
        stream = count_stream(kim.id)
        events = [await anext(stream) for _ in range(3)]
        await stream.aclose()
        return events

    events = run(scenario())
    assert "event: mail\ndata: 1\n\n" in events
    assert not hub._user_subscribers
    del asyncio


# 2·3단계: 회신, 특정인 회신, 검색, 알림 ---------------------------------------------------------


def reply(user_browser, post_id: int, body: str, targets=(), files=()):
    return user_browser.post(
        f"/mail/{post_id}/replies",
        data={"body": body, "target": [f"u:{user.id}" for user in targets]},
        files=[("files", (name, io.BytesIO(content))) for name, content in files] or None,
    )


def reply_id(response) -> int:
    return int(re.search(r"#post-(\d+)", response.headers["HX-Redirect"]).group(1))


def test_reply_all_reaches_every_participant() -> None:
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    post_id = mail_id(send(browser(sender), to=[kim], cc=[lee]))
    for user in (sender, kim, lee):
        browser(user).get(f"/mail/{post_id}")
    response = reply(browser(kim), post_id, "전체에게 답합니다")
    assert response.status_code == 200, response.text
    # 회신한 사람 말고는 다시 안 읽음이 된다.
    assert run(count_state(kim.id)).mail == 0
    assert run(count_state(lee.id)).mail == 1
    assert run(count_state(sender.id)).mail == 1
    assert "mail-row unread" in browser(sender).get("/mail/sent").text
    assert "회신 1" in browser(lee).get("/mail").text
    for user in (sender, lee):
        assert "전체에게 답합니다" in browser(user).get(f"/mail/{post_id}").text
    assert reply(browser(add_user("남")), post_id, "끼어들기").status_code == 404
    assert reply(browser(kim), post_id, " ").status_code == 400


def test_private_reply_is_hidden_from_others() -> None:
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    post_id = mail_id(send(browser(sender), to=[kim, lee]))
    browser(lee).get(f"/mail/{post_id}")
    response = reply(
        browser(kim), post_id, "보낸 분께만", targets=[sender], files=[("p.txt", b"x")]
    )
    private_id = reply_id(response)

    async def file_id():
        async with SessionLocal() as session:
            return await session.scalar(
                select(Attachment.id).where(Attachment.post_id == private_id)
            )

    attachment = run(file_id())
    # 특정인 회신은 대상에게만 안 읽음이 된다.
    assert run(count_state(lee.id)).mail == 0
    assert run(count_state(sender.id)).mail == 1
    sender_page = browser(sender).get(f"/mail/{post_id}").text
    assert "보낸 분께만" in sender_page and "🔒 보냄에게" in sender_page
    lee_browser = browser(lee)
    page = lee_browser.get(f"/mail/{post_id}").text
    assert "보낸 분께만" not in page and '회신 <span class="muted">0</span>' in page
    assert "회신" not in lee_browser.get("/mail").text.split("mail-list")[1].split("</ul>")[0]
    assert lee_browser.get(f"/attachments/{attachment}").status_code == 404
    assert lee_browser.get(f"/posts/{private_id}").status_code == 404
    assert "찾은 글이 없습니다" in lee_browser.get("/search?q=보낸 분께만").text
    assert "보낸 분께만" in browser(sender).get("/search?q=보낸 분께만").text
    # 이어 답하기는 쓴 사람과 대상에서 나를 뺀 사람으로 채운다.
    answer = browser(sender).get(f"/mail/{post_id}?answer={private_id}").text
    assert f"u:{kim.id}" in answer.split('data-name="target"')[1].split("</div>")[0]


def test_private_reply_targets_must_be_participants() -> None:
    sender, kim, outsider = add_user("보냄"), add_user("김"), add_user("남")
    post_id = mail_id(send(browser(sender), to=[kim]))
    assert reply(browser(kim), post_id, "x", targets=[outsider]).status_code == 400
    team = add_department("팀")
    bad = browser(kim).post(
        f"/mail/{post_id}/replies", data={"body": "x", "target": [f"d:{team.id}"]}
    )
    assert bad.status_code == 400
    people = browser(kim).get(f"/mail/{post_id}/people").json()
    assert [row["id"] for row in people] == [f"u:{sender.id}"]
    assert browser(kim).get(f"/mail/{post_id}/people?q=없는이름").json() == []


def test_answer_sender_prefills_target() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim]))
    page = browser(kim).get(f"/mail/{post_id}?answer=sender").text
    assert f"u:{sender.id}" in page.split('data-name="target"')[1].split("</div>")[0]


def test_generic_post_routes_refuse_mail() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim]))
    kim_browser, sender_browser = browser(kim), browser(sender)
    assert kim_browser.post(f"/posts/{post_id}/replies", data={"body": "x"}).status_code == 409
    assert kim_browser.get(f"/posts/{post_id}/thread").status_code == 409
    assert kim_browser.post(f"/posts/{post_id}/reactions", data={"emoji": "👍"}).status_code == 409
    assert sender_browser.get(f"/posts/{post_id}/edit").status_code == 409
    assert sender_browser.post(f"/posts/{post_id}/edit", data={"body": "고침"}).status_code == 409
    assert sender_browser.post(f"/posts/{post_id}/delete").status_code == 409
    assert sender_browser.post(f"/posts/{post_id}/pin").status_code == 400
    replied = reply_id(reply(kim_browser, post_id, "회신"))
    assert kim_browser.post(f"/posts/{replied}/edit", data={"body": "고침"}).status_code == 409
    assert kim_browser.post(f"/posts/{replied}/delete").status_code == 409


def test_search_includes_my_mail_only() -> None:
    sender, kim, other = add_user("보냄"), add_user("김"), add_user("남")
    post_id = mail_id(send(browser(sender), to=[kim], title="분기 예산", body="예산 초안"))
    reply(browser(kim), post_id, "예산 확인했습니다")
    found = browser(kim).get("/search?q=예산").text
    assert f'href="/mail/{post_id}"' in found and f"/mail/{post_id}#post-" in found
    assert "찾은 글이 없습니다" in browser(other).get("/search?q=예산").text
    # 받은 메일함 검색은 제목과 본문을 본다.
    assert "분기 예산" in browser(kim).get("/mail?q=초안").text
    assert "분기 예산" not in browser(kim).get("/mail?q=없는말").text


def test_mail_notifications(monkeypatch) -> None:
    from app.core.config import get_settings
    from app.models import PushOutbox
    from app.services import notify, push

    settings = get_settings()
    monkeypatch.setattr(settings, "vapid_private_key", push.generate_private_key())
    monkeypatch.setattr(settings, "vapid_subject", "mailto:push@example.com")
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    post_id = mail_id(send(browser(sender), to=[kim], cc=[lee], ack=[lee]))
    private_id = reply_id(reply(browser(kim), post_id, "비밀 회신", targets=[sender]))

    async def outbox():
        async with SessionLocal() as session:
            rows = list(await session.scalars(select(PushOutbox).order_by(PushOutbox.id)))
            decisions = [await notify.decide(session, row) for row in rows]
            return [(row.user_id, row.kind, row.post_id) for row in rows], decisions

    rows, decisions = run(outbox())
    assert (kim.id, "mail", post_id) in rows
    # 확인 요청이 새 메일보다 커서 한 건으로 합쳐진다.
    assert (lee.id, "mention", post_id) in rows and (lee.id, "mail", post_id) not in rows
    assert (sender.id, "mail_reply", private_id) in rows
    assert all(user_id != lee.id for user_id, kind, _ in rows if kind == "mail_reply")
    for decision in decisions:
        assert decision.message is not None, decision.reason
        assert decision.message["body"] == "메일"
        assert "비밀" not in str(decision.message) and "안건" not in str(decision.message)


# 4단계: 발송 취소, 전달, 다시 쓰기, 감사 로그 -------------------------------------------------


def test_recall_before_anyone_opens() -> None:
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    post_id = mail_id(send(browser(sender), to=[kim], cc=[lee], ack=[kim], title="잘못 보냄"))
    sender_browser = browser(sender)
    assert "발송 취소" in sender_browser.get(f"/mail/{post_id}").text
    assert browser(kim).post(f"/mail/{post_id}/recall").status_code == 409
    assert sender_browser.post(f"/mail/{post_id}/recall").status_code == 200
    kim_browser = browser(kim)
    assert kim_browser.get(f"/mail/{post_id}").status_code == 404
    assert "잘못 보냄" not in kim_browser.get("/mail").text
    assert run(count_state(kim.id)).todo == 0 and run(count_state(kim.id)).mail == 0
    sent = sender_browser.get("/mail/sent").text
    assert "잘못 보냄" in sent and "발송 취소" in sent
    page = sender_browser.get(f"/mail/{post_id}").text
    assert "다시 쓰기" in page and 'hx-post="/mail/{post_id}/recall"' not in page
    assert sender_browser.post(f"/mail/{post_id}/recall").status_code == 409
    assert reply(sender_browser, post_id, "x").status_code == 409


def test_recall_is_refused_after_open_or_an_hour() -> None:
    from datetime import UTC, datetime, timedelta

    sender, kim = add_user("보냄"), add_user("김")
    opened = mail_id(send(browser(sender), to=[kim]))
    browser(kim).get(f"/mail/{opened}")
    assert browser(sender).post(f"/mail/{opened}/recall").status_code == 409
    late = mail_id(send(browser(sender), to=[kim]))

    async def age() -> None:
        async with SessionLocal() as session:
            row = await session.get(Mail, late)
            row.sent_at = datetime.now(UTC) - timedelta(hours=1, minutes=1)
            await session.commit()

    run(age())
    assert "발송 취소</button>" not in browser(sender).get(f"/mail/{late}").text
    assert browser(sender).post(f"/mail/{late}/recall").status_code == 409


def test_recall_audit_hides_mail_title() -> None:
    sender, kim = add_user("admin"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim], title="비밀 제목"))
    browser(sender).post(f"/mail/{post_id}/recall")
    audit = browser(sender).get("/admin/audit?action=mail.").text
    assert "메일 발송 취소" in audit and "비밀 제목" not in audit


def test_rewrite_recalled_mail() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(
        send(browser(sender), to=[kim], title="다시 보낼 메일", files=[("a.txt", b"1")])
    )
    browser(sender).post(f"/mail/{post_id}/recall")
    form = browser(sender).get(f"/mail/new?rewrite={post_id}").text
    assert "다시 보낼 메일" in form and f"u:{kim.id}" in form and "a.txt" in form
    assert browser(kim).get(f"/mail/new?rewrite={post_id}").status_code == 404
    other = mail_id(send(browser(sender), to=[kim]))
    assert browser(sender).get(f"/mail/new?rewrite={other}").status_code == 404


def test_forward_copies_body_and_files() -> None:
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    original = mail_id(
        send(browser(sender), to=[kim], title="원 제목", body="원 본문", files=[("f.txt", b"x")])
    )
    reply(browser(kim), original, "옮기지 않을 회신")
    form = browser(kim).get(f"/mail/new?forward={original}").text
    assert "FW: 원 제목" in form and "&gt; 원 본문" in form and "옮기지 않을 회신" not in form
    assert browser(lee).get(f"/mail/new?forward={original}").status_code == 404

    async def files(post_id):
        async with SessionLocal() as session:
            return list(
                await session.scalars(select(Attachment).where(Attachment.post_id == post_id))
            )

    (source_file,) = run(files(original))
    forwarded = mail_id(
        browser(kim).post(
            "/mail",
            data={
                "title": "FW: 원 제목",
                "body": "> 원 본문",
                "to": [f"u:{lee.id}"],
                "action": "send",
                "source_post_id": original,
                "source_kind": "forward",
                "source_files": [source_file.id],
            },
        )
    )
    (copy,) = run(files(forwarded))
    assert copy.file_name == "f.txt" and copy.storage_key != source_file.storage_key
    assert browser(lee).get(f"/attachments/{copy.id}").status_code == 200
    # 원 메일 링크는 원 메일의 참여자에게만 보인다.
    assert f'href="/mail/{original}"' not in browser(lee).get(f"/mail/{forwarded}").text
    assert f'href="/mail/{original}"' in browser(kim).get(f"/mail/{forwarded}").text
    assert browser(lee).get(f"/mail/{original}").status_code == 404
    # 남의 메일 첨부는 전달할 수 없다.
    bad = browser(lee).post(
        "/mail",
        data={
            "title": "x",
            "to": [f"u:{kim.id}"],
            "action": "send",
            "source_post_id": original,
            "source_files": [source_file.id],
        },
    )
    assert bad.status_code == 400


def test_mail_body_and_replies_render_markdown() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim], body="**굵게** <script>x</script>"))
    reply(browser(kim), post_id, "회신 *기울임*")
    page = browser(sender).get(f"/mail/{post_id}").text
    assert "<strong>굵게</strong>" in page and "<em>기울임</em>" in page
    assert "&lt;p&gt;" not in page and "<script>x" not in page


def test_mailbox_row_expands_detail() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim], body="펼친 본문", files=[("a.txt", b"1")]))
    kim_browser = browser(kim)
    inbox = kim_browser.get("/mail").text
    assert f'data-mail-detail="{post_id}"' in inbox and 'class="mail-file"' in inbox
    # 채널 화면처럼 왼쪽에 보관함, 오른쪽에 메일을 열 쓰레드 창이 있다.
    assert 'class="sidebar mail-sidebar"' in inbox and 'id="thread"' in inbox
    assert "사내 직원끼리만 주고받는 메일입니다." in inbox
    assert '<a href="/mail" class="has-unread" aria-current="page">' in inbox
    detail = kim_browser.get(f"/mail/{post_id}/detail")
    assert detail.status_code == 200
    assert "펼친 본문" in detail.text and "전체 화면으로 보기" in detail.text
    assert f'data-mail-open="{post_id}"' in detail.text and 'hx-target="#thread"' in detail.text
    assert "<html" not in detail.text
    # 펼쳐도 연 것으로 친다.
    assert boxes(post_id)[kim.id].opened_at is not None
    assert browser(add_user("남")).get(f"/mail/{post_id}/detail").status_code == 404
    signed_in = browser(sender)
    signed_in.post("/mail", data={"title": "초안", "action": "draft"})
    draft_id = int(re.search(r"draft=(\d+)", signed_in.get("/mail/drafts").text).group(1))
    assert "data-mail-detail" not in signed_in.get("/mail/drafts").text
    assert signed_in.get(f"/mail/{draft_id}/detail").status_code == 404


def test_expanded_mail_buttons_work_in_place() -> None:
    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim], ack=[kim], title="펼쳐서 처리"))
    kim_browser = browser(kim)
    compact = {"compact": "true"}
    # 읽음 확인: 화면을 옮기지 않고 펼친 내용과 목록 줄의 표시를 새로 그린다.
    acked = kim_browser.post(f"/mail/{post_id}/ack", data=compact)
    assert acked.status_code == 200 and "HX-Redirect" not in acked.headers
    assert "전체 화면으로 보기" in acked.text and "읽음 확인</button>" not in acked.text
    assert f'id="mail-flags-{post_id}" class="mail-flags" hx-swap-oob="true"></span>' in acked.text
    # 회신: 펼친 내용에 회신이 붙고 목록 줄의 회신 수가 바뀐다.
    replied = kim_browser.post(
        f"/mail/{post_id}/replies", data={"body": "펼친 채로 회신", **compact}
    )
    assert "HX-Redirect" not in replied.headers and "펼친 채로 회신" in replied.text
    assert "회신 1</span>" in replied.text
    # 보낸 사람에게 회신 단추는 펼친 칸 안에서 받는 사람을 채운다.
    answer = kim_browser.get(f"/mail/{post_id}/detail?answer=sender").text
    assert f"u:{sender.id}" in answer.split('data-name="target"')[1].split("</div>")[0]
    # 휴지통·되돌리기: 그 줄을 목록에서 지우고 안내를 띄운다.
    trashed = kim_browser.post(f"/mail/{post_id}/trash", data=compact)
    assert f'<li id="mail-row-{post_id}" hx-swap-oob="delete"></li>' == trashed.text
    toast = json.loads(trashed.headers["HX-Trigger"])
    assert toast == {"baro-toast": "휴지통으로 옮겼습니다."}
    restored = kim_browser.post(f"/mail/{post_id}/restore", data=compact)
    assert "HX-Redirect" not in restored.headers and "mail-row" in restored.text
    # 발송 취소도 펼친 칸 안에서 처리한다.
    other = mail_id(send(browser(sender), to=[kim]))
    recalled = browser(sender).post(f"/mail/{other}/recall", data=compact)
    assert "HX-Redirect" not in recalled.headers and "다시 쓰기" in recalled.text
    # 전체 화면에서는 지금처럼 화면을 옮긴다.
    assert "HX-Redirect" in kim_browser.post(f"/mail/{post_id}/trash").headers


def test_activity_marker_follows_visible_mail_only() -> None:
    from app.services.mail import activity_marker

    async def marker(user) -> int:
        async with SessionLocal() as session:
            return await activity_marker(session, user.id)

    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    assert run(marker(kim)) == 0
    post_id = mail_id(send(browser(sender), to=[kim, lee]))
    assert run(marker(kim)) == post_id == run(marker(sender))
    full = reply_id(reply(browser(kim), post_id, "모두에게"))
    assert run(marker(lee)) == full
    # 특정인 회신은 대상이 아닌 사람의 번호를 바꾸지 않는다.
    private = reply_id(reply(browser(kim), post_id, "보낸 분께", targets=[sender]))
    assert run(marker(sender)) == private and run(marker(lee)) == full
    # 발송 취소한 메일은 받는 사람의 번호에서 빠진다.
    other = mail_id(send(browser(sender), to=[lee]))
    assert run(marker(lee)) == other
    browser(sender).post(f"/mail/{other}/recall")
    assert run(marker(lee)) == full


def test_replies_list_refresh() -> None:
    sender, kim, lee = add_user("보냄"), add_user("김"), add_user("이")
    post_id = mail_id(send(browser(sender), to=[kim, lee]))
    reply(browser(kim), post_id, "새로 온 회신")
    reply(browser(kim), post_id, "이씨 모르게", targets=[sender])
    lee_browser = browser(lee)
    assert run(count_state(lee.id)).mail == 1
    part = lee_browser.get(f"/mail/{post_id}/replies?compact=true")
    assert part.status_code == 200 and "<html" not in part.text
    assert "새로 온 회신" in part.text and "이씨 모르게" not in part.text
    assert f'id="mail-replies-{post_id}" class="muted" hx-swap-oob="true">💬 회신 1<' in part.text
    # 화면에 보인 회신까지 읽은 것이 된다.
    assert run(count_state(lee.id)).mail == 0
    assert browser(add_user("남")).get(f"/mail/{post_id}/replies").status_code == 404


def test_count_stream_sends_mail_activity() -> None:
    from app.routers.events import count_stream

    sender, kim = add_user("보냄"), add_user("김")
    post_id = mail_id(send(browser(sender), to=[kim]))

    async def scenario() -> list[str]:
        stream = count_stream(kim.id)
        events = [await anext(stream) for _ in range(4)]
        await stream.aclose()
        return events

    assert f"event: mail-activity\ndata: {post_id}\n\n" in run(scenario())
