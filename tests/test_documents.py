"""F-40~43: 문서 채널."""

import io

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import PostRevision
from tests.conftest import FULL, add_channel, add_group, add_user, browser, grant, run


@pytest.fixture
def shelf():
    owner = add_user("owner")
    channel = add_channel(add_group(owner), "규정집", "doc")
    grant(channel, owner, **FULL)
    reader = add_user("reader")
    grant(channel, reader, read="allow", reply_read="allow", reply_write="allow")
    return owner, channel, reader


def create(signed_in, channel, title="휴가 규정", body="연차는 15일", files=None):
    response = signed_in.post(
        f"/channels/{channel.id}/docs", data={"title": title, "body": body}, files=files
    )
    assert response.status_code == 200, response.text
    return int(response.headers["HX-Redirect"].rsplit("/", 1)[1])


def test_document_list_replaces_timeline(shelf) -> None:
    owner, channel, reader = shelf
    post = create(browser(owner), channel)
    page = browser(reader).get(f"/channels/{channel.id}").text
    assert 'class="list doc-list"' in page and f'href="/posts/{post}"' in page
    assert "휴가 규정" in page and "연차는 15일" not in page
    assert "연차는 15일" in browser(reader).get(f"/posts/{post}").text
    # 목록에서 고르면 그 행 아래에 펼칠 내용과 오른쪽 쓰레드를 불러온다.
    assert f'data-doc-detail="{post}"' in page
    detail = browser(reader).get(f"/posts/{post}/detail").text
    assert "연차는 15일" in detail and f'data-thread="/posts/{post}/thread"' in detail
    # 펼친 화면도 전체 화면처럼 내용·버전 탭으로 나뉜다.
    assert 'data-tab="versions"' in detail and f'id="doc-versions-{post}"' in detail


def test_document_needs_title_and_write(shelf) -> None:
    owner, channel, reader = shelf
    url = f"/channels/{channel.id}/docs"
    assert browser(owner).post(url, data={"title": " ", "body": "x"}).status_code == 400
    assert browser(reader).post(url, data={"title": "x", "body": "x"}).status_code == 403
    assert (
        browser(owner).post(f"/channels/{channel.id}/posts", data={"body": "x"}).status_code == 409
    )


def test_edit_keeps_every_previous_version_with_title(shelf) -> None:
    owner, channel, reader = shelf
    author = browser(owner)
    post = create(author, channel)
    author.post(f"/posts/{post}/edit", data={"title": "휴가 규정", "body": "연차는 16일"})
    author.post(f"/posts/{post}/edit", data={"title": "휴가 규정 개정", "body": "연차는 16일"})

    async def versions() -> list[tuple[int, str, str]]:
        async with SessionLocal() as session:
            rows = await session.scalars(select(PostRevision).order_by(PostRevision.version))
            return [(row.version, row.title, row.body_md) for row in rows]

    assert run(versions()) == [(1, "휴가 규정", "연차는 15일"), (2, "휴가 규정", "연차는 16일")]
    viewer = browser(reader)
    # 전체 화면은 내용과 버전 탭으로 나뉘고, 이전 버전은 버전 탭에서 본다.
    screen = viewer.get(f"/posts/{post}").text
    assert 'data-tab="versions"' in screen and f'hx-get="/posts/{post}/versions"' in screen
    page = viewer.get(f"/posts/{post}/versions").text
    current, older = page.split("버전 2</strong>")
    assert "버전 3</strong>" in current and "현재" in current and "연차는 16일" not in current
    assert "연차는 16일" in older and "버전 1</strong>" in older and "연차는 15일" in older
    # 예전 주소는 버전 탭으로 보낸다.
    moved = viewer.get(f"/posts/{post}/revisions", follow_redirects=False)
    assert moved.headers["location"] == f"/posts/{post}?tab=versions"
    assert 'data-tab-initial="versions"' in viewer.get(moved.headers["location"]).text
    assert "휴가 규정 개정" in browser(reader).get(f"/channels/{channel.id}").text


def test_revisions_are_read_only_and_document_only(shelf) -> None:
    owner, channel, _ = shelf
    talk = add_channel(add_group(owner, "소통"), "일반")
    grant(talk, owner, **FULL)
    signed_in = browser(owner)
    created = signed_in.post(f"/channels/{talk.id}/posts", data={"body": "글"})
    post = int(created.text.split('id="post-')[1].split('"')[0])
    assert signed_in.get(f"/posts/{post}/revisions").status_code == 404
    document = create(signed_in, channel)
    assert signed_in.post(f"/posts/{document}/revisions").status_code == 405
    assert signed_in.get(f"/posts/{post}/versions").status_code == 404
    assert signed_in.get(f"/posts/{post}/detail").status_code == 404
    assert 'data-tab="versions"' not in signed_in.get(f"/posts/{post}").text


def test_documents_cannot_be_deleted_by_anyone(shelf) -> None:
    owner, channel, _ = shelf
    author = browser(owner)
    post = create(author, channel, files=[("files", ("a.txt", io.BytesIO(b"x")))])
    assert author.post(f"/posts/{post}/delete").status_code == 403
    assert author.post("/attachments/1/delete").status_code == 403
    page = author.get(f"/posts/{post}").text
    assert f'hx-post="/posts/{post}/delete"' not in page
    assert 'hx-post="/attachments/1/delete"' not in page


def test_document_replies_follow_normal_rules(shelf) -> None:
    owner, channel, reader = shelf
    post = create(browser(owner), channel)
    signed_in = browser(reader)
    reply = signed_in.post(f"/posts/{post}/replies", data={"body": "질문"})
    reply_id = int(reply.text.split('id="post-')[1].split('"')[0])
    assert signed_in.post(f"/posts/{reply_id}/delete").status_code == 200


def test_reader_without_read_sees_only_own_documents(shelf) -> None:
    owner, channel, _ = shelf
    writer = add_user("writer")
    grant(channel, writer, write="allow")
    create(browser(owner), channel, title="남의 문서")
    mine = browser(writer)
    create(mine, channel, title="내 문서")
    page = mine.get(f"/channels/{channel.id}").text
    assert "내 문서" in page and "남의 문서" not in page


def test_document_mentions_create_acks(shelf) -> None:
    owner, channel, reader = shelf
    from app.services.delivery import todo_count

    create(browser(owner), channel, body="@reader 확인")
    assert run(todo_count(reader.id)) == 1


def test_only_managers_edit_documents(shelf) -> None:
    owner, channel, _ = shelf
    writer = add_user("writer")
    grant(channel, writer, read="allow", write="allow", reply_read="allow", reply_write="allow")
    mine = browser(writer)
    post = create(mine, channel, title="내 문서")
    # 올린 사람이라도 관리자가 아니면 본문을 고치지 못하고 쓰레드에 남긴다.
    assert (
        mine.post(f"/posts/{post}/edit", data={"title": "내 문서", "body": "바꿈"}).status_code
        == 403
    )
    assert mine.get(f"/posts/{post}/edit").status_code == 403
    card = mine.get(f"/posts/{post}/card").text
    assert f'hx-get="/posts/{post}/edit"' not in card and "답글로 남겨 주세요" in card
    manager = browser(owner)
    assert f'hx-get="/posts/{post}/edit"' in manager.get(f"/posts/{post}/card").text
    edited = manager.post(f"/posts/{post}/edit", data={"title": "내 문서", "body": "관리자가 고침"})
    assert edited.status_code == 200 and "관리자가 고침" in edited.text


def test_new_version_replaces_file_and_keeps_old_one(shelf) -> None:
    owner, channel, reader = shelf
    manager = browser(owner)
    post = create(manager, channel, files=[("files", ("규정.txt", io.BytesIO(b"v1")))])
    form = manager.get(f"/posts/{post}/edit").text
    old = int(form.split('name="drop_file" value="')[1].split('"')[0])
    response = manager.post(
        f"/posts/{post}/edit",
        data={"title": "휴가 규정", "body": "연차는 15일", "drop_file": str(old)},
        files=[("files", ("규정.txt", io.BytesIO(b"v2")))],
    )
    assert response.status_code == 200, response.text
    new = int(response.text.split('href="/attachments/')[1].split("?")[0])
    assert new != old and f'href="/attachments/{old}?' not in response.text
    viewer = browser(reader)
    assert viewer.get(f"/attachments/{new}").content == b"v2"
    # 버전 탭에서 바꾸기 전 파일을 받을 수 있다.
    current, older = viewer.get(f"/posts/{post}/versions").text.split("버전 1</strong>")
    assert f"/attachments/{new}?" in current and f"/attachments/{old}?" not in current
    assert (
        f'href="/attachments/{old}?download=true"' in older and f"/attachments/{new}?" not in older
    )
    # 문서 파일은 오른쪽에 등록일을 보여 준다.
    assert 'class="file-date muted"' in viewer.get(f"/posts/{post}").text
    assert viewer.get(f"/attachments/{old}").content == b"v1"
    # 파일만 남은 문서는 본문을 비워도 된다. 아무것도 없으면 안 된다.
    assert (
        manager.post(f"/posts/{post}/edit", data={"title": "휴가 규정", "body": ""}).status_code
        == 200
    )
    emptied = manager.post(
        f"/posts/{post}/edit", data={"title": "휴가 규정", "body": "", "drop_file": str(new)}
    )
    assert emptied.status_code == 400


def test_new_document_warns_about_same_title(shelf) -> None:
    owner, channel, reader = shelf
    post = create(browser(owner), channel)
    url = f"/channels/{channel.id}/docs/same-title"
    manager = browser(owner)
    found = manager.get(url, params={"title": " 휴가 규정 "}).text
    assert f'href="/posts/{post}"' in found and "새 버전" in found
    assert manager.get(url, params={"title": "출장 규정"}).text.strip() == ""
    writer = add_user("writer")
    grant(channel, writer, read="allow", write="allow")
    assert "쓰레드에 남겨" in browser(writer).get(url, params={"title": "휴가 규정"}).text
    assert browser(reader).get(url, params={"title": "휴가 규정"}).status_code == 403
    # 알리기만 하고 막지는 않는다.
    create(manager, channel)


def test_new_document_opens_in_channel_popup(shelf) -> None:
    owner, channel, _ = shelf
    signed_in = browser(owner)
    page = signed_in.get(f"/channels/{channel.id}").text
    assert f'href="/channels/{channel.id}/docs/new" data-task-modal' in page
    # 채널 화면의 팝업에는 입력 칸만 그리고, 주소로 열면 전체 화면이다.
    popup = signed_in.get(
        f"/channels/{channel.id}/docs/new", headers={"HX-Target": "task-modal-body"}
    ).text
    assert 'id="task-modal-title">새 문서' in popup and "<html" not in popup
    assert f'hx-post="/channels/{channel.id}/docs"' in popup
    assert "<html" in signed_in.get(f"/channels/{channel.id}/docs/new").text
    # 팝업에서 올리면 옮기지 않고 채널 화면에 알려 새 문서를 펼치게 한다.
    headers = {
        "X-CSRF-Token": signed_in.token,
        "HX-Request": "true",
        "HX-Current-URL": f"http://testserver/channels/{channel.id}",
    }
    response = signed_in.http.post(
        f"/channels/{channel.id}/docs", data={"title": "출장 규정", "body": "본문"}, headers=headers
    )
    assert response.status_code == 200 and "HX-Redirect" not in response.headers
    assert '"task-saved"' in response.headers["HX-Trigger"]
    assert '"created": true' in response.headers["HX-Trigger"]


def test_thread_root_folds_to_one_line(shelf) -> None:
    owner, channel, reader = shelf
    post = create(browser(owner), channel, body="연차는 15일\n\n" + "긴 본문 " * 200)
    thread = browser(reader).get(f"/posts/{post}/thread").text
    root = thread.split('class="thread-root"')[1].split('id="thread-list"')[0]
    # 원글은 한 줄(제목 · 본문 앞부분)로 접어 두고, 누르면 아래로 펼친다.
    assert '<details class="thread-root-fold">' in root
    line = root.split('class="thread-root-line">')[1].split("</span>")[0]
    assert line.startswith("휴가 규정 · 연차는 15일") and len(line) < 320
    assert "<p>" not in line and '<div class="body">' in root


def test_edit_form_field_does_not_shadow_form_remove(shelf) -> None:
    owner, channel, _ = shelf
    manager = browser(owner)
    post = create(manager, channel, files=[("files", ("a.txt", io.BytesIO(b"x")))])
    # name="remove"는 form.remove()를 가려 취소해도 수정 화면이 남는다.
    form = manager.get(f"/posts/{post}/edit").text
    assert 'name="drop_file"' in form and 'name="remove"' not in form
