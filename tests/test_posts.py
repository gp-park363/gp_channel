from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.models import AuditLog, Post, PostRevision
from tests.conftest import (
    FULL,
    add_channel,
    add_group,
    add_user,
    browser,
    grant,
    post_id,
    run,
)


@pytest.fixture
def space():
    owner = add_user("owner")
    channel = add_channel(add_group(owner))
    grant(channel, owner, **FULL)
    return owner, channel


def write(signed_in, channel, body="본문") -> int:
    response = signed_in.post(f"/channels/{channel.id}/posts", data={"body": body})
    assert response.status_code == 200, response.text
    return post_id(response)


def reply(signed_in, parent: int, body="답글") -> int:
    response = signed_in.post(f"/posts/{parent}/replies", data={"body": body})
    assert response.status_code == 200, response.text
    return post_id(response)


def load_post(identifier: int) -> Post:
    async def load() -> Post:
        async with SessionLocal() as session:
            return await session.get(Post, identifier)

    return run(load())


def test_reader_cannot_write_and_stranger_cannot_enter(space) -> None:
    _, channel = space
    reader = add_user("reader")
    grant(channel, reader, read="allow")
    response = browser(reader).post(f"/channels/{channel.id}/posts", data={"body": "x"})
    assert response.status_code == 403
    assert browser(add_user("stranger")).get(f"/channels/{channel.id}").status_code == 404


def test_write_only_user_sees_only_own_posts(space) -> None:
    owner, channel = space
    writer = add_user("writer")
    grant(channel, writer, write="allow", reply_read="allow", reply_write="allow")
    author = browser(owner)
    others = write(author, channel, "남의글내용")
    signed_in = browser(writer)
    mine = write(signed_in, channel, "내글내용")

    page = signed_in.get(f"/channels/{channel.id}").text
    assert "내글내용" in page and "남의글내용" not in page
    assert signed_in.get(f"/posts/{others}/card").status_code == 404
    assert signed_in.get(f"/posts/{others}/thread").status_code == 404
    assert signed_in.post(f"/posts/{others}/replies", data={"body": "x"}).status_code == 404
    assert signed_in.get(f"/posts/{mine}/thread").status_code == 200
    reply(signed_in, mine)


def test_older_page_filters_for_write_only_user(space) -> None:
    owner, channel = space
    writer = add_user("writer")
    grant(channel, writer, write="allow")
    author = browser(owner)
    write(author, channel, "남의글내용")
    last = write(browser(writer), channel, "내글")
    page = browser(writer).get(f"/channels/{channel.id}/posts?before={last + 1}")
    assert "내글" in page.text and "남의글내용" not in page.text


def test_reply_permissions(space) -> None:
    owner, channel = space
    parent = write(browser(owner), channel)
    reader = add_user("reader")
    grant(channel, reader, read="allow")
    signed_in = browser(reader)
    assert signed_in.get(f"/posts/{parent}/thread").status_code == 404
    assert signed_in.post(f"/posts/{parent}/replies", data={"body": "x"}).status_code == 403


def test_reply_reader_without_reply_write(space) -> None:
    owner, channel = space
    parent = write(browser(owner), channel)
    reader = add_user("reader")
    grant(channel, reader, read="allow", reply_read="allow")
    signed_in = browser(reader)
    assert signed_in.get(f"/posts/{parent}/thread").status_code == 200
    assert signed_in.post(f"/posts/{parent}/replies", data={"body": "x"}).status_code == 403


def test_threads_have_one_level(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    child = reply(signed_in, write(signed_in, channel))
    assert signed_in.post(f"/posts/{child}/replies", data={"body": "x"}).status_code == 400


def test_edit_keeps_history_and_marks_edited(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    created = write(signed_in, channel, "처음")
    response = signed_in.post(f"/posts/{created}/edit", data={"body": "나중"})
    assert "나중" in response.text and "수정됨" in response.text

    async def revisions() -> list[PostRevision]:
        async with SessionLocal() as session:
            return list(await session.scalars(select(PostRevision)))

    (revision,) = run(revisions())
    assert (revision.version, revision.body_md) == (1, "처음")


def test_only_author_can_edit_or_delete(space) -> None:
    owner, channel = space
    created = write(browser(owner), channel)
    other = add_user("other")
    grant(channel, other, **FULL)
    signed_in = browser(other)
    assert signed_in.post(f"/posts/{created}/edit", data={"body": "x"}).status_code == 403
    assert signed_in.post(f"/posts/{created}/delete").status_code == 403


def test_admin_cannot_delete_others_post_without_being_author(space) -> None:
    owner, channel = space
    created = write(browser(owner), channel)
    admin = add_user("admin")
    grant(channel, admin, **FULL)
    assert browser(admin).post(f"/posts/{created}/delete").status_code == 403


def test_deleted_post_is_hidden_but_keeps_body_and_audit(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    created = write(signed_in, channel, "지울내용")
    response = signed_in.post(f"/posts/{created}/delete")
    assert response.status_code == 200 and f'id="post-{created}"' not in response.text
    page = signed_in.get(f"/channels/{channel.id}").text
    assert f'id="post-{created}"' not in page and "삭제된 글" not in page
    assert signed_in.get(f"/posts/{created}").status_code == 404
    assert signed_in.get(f"/posts/{created}/thread").status_code == 404

    stored = load_post(created)
    assert stored.body_md == "지울내용" and stored.deleted_by == owner.id

    async def audit() -> AuditLog:
        async with SessionLocal() as session:
            return await session.scalar(select(AuditLog).where(AuditLog.action == "post.delete"))

    assert run(audit()).target_id == created


def test_post_with_live_reply_cannot_be_deleted_until_reply_author_deletes(space) -> None:
    owner, channel = space
    replier = add_user("replier")
    grant(channel, replier, **FULL)
    author = browser(owner)
    other = browser(replier)
    created = write(author, channel)
    child = reply(other, created)
    assert author.post(f"/posts/{created}/delete").status_code == 409
    assert other.post(f"/posts/{child}/delete").status_code == 200
    thread = author.get(f"/posts/{created}/thread").text
    assert f'id="post-{child}"' not in thread and "삭제된 글" not in thread
    assert author.post(f"/posts/{created}/delete").status_code == 200


def test_cannot_reply_to_deleted_post(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    created = write(signed_in, channel)
    signed_in.post(f"/posts/{created}/delete")
    assert signed_in.post(f"/posts/{created}/replies", data={"body": "x"}).status_code == 409


def test_reaction_toggle_counts_and_names(space) -> None:
    owner, channel = space
    reader = add_user("reader")
    grant(channel, reader, read="allow")
    created = write(browser(owner), channel)
    signed_in = browser(reader)
    response = signed_in.post(f"/posts/{created}/reactions", data={"emoji": "👍"})
    assert "👍 1" in response.text and 'title="reader"' in response.text
    response = browser(owner).post(f"/posts/{created}/reactions", data={"emoji": "👍"})
    assert "👍 2" in response.text
    response = signed_in.post(f"/posts/{created}/reactions", data={"emoji": "👍"})
    assert "👍 1" in response.text


def test_reaction_rejects_unknown_emoji_and_write_only_user(space) -> None:
    owner, channel = space
    writer = add_user("writer")
    grant(channel, writer, write="allow")
    signed_in = browser(writer)
    created = write(signed_in, channel)
    assert signed_in.post(f"/posts/{created}/reactions", data={"emoji": "👍"}).status_code == 403
    author = browser(owner)
    target = write(author, channel)
    assert author.post(f"/posts/{target}/reactions", data={"emoji": "x"}).status_code == 400


def test_pin_only_manager_and_limit() -> None:
    owner = add_user("owner")
    channel = add_channel(add_group(owner), pin_limit=1)
    member = add_user("member")
    grant(channel, owner, **FULL)
    grant(channel, member, **FULL)
    manager = browser(owner)
    first = write(manager, channel)
    second = write(manager, channel)
    assert browser(member).post(f"/posts/{first}/pin").status_code == 403
    assert manager.post(f"/posts/{first}/pin").status_code == 200
    response = manager.post(f"/posts/{second}/pin")
    assert response.status_code == 409 and "1개" in response.json()["detail"]
    assert manager.post(f"/posts/{first}/pin").status_code == 200
    assert manager.post(f"/posts/{second}/pin").status_code == 200


def test_replies_cannot_be_pinned_and_deleted_post_leaves_pin_list(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    created = write(signed_in, channel, "고정글")
    child = reply(signed_in, created)
    assert signed_in.post(f"/posts/{child}/pin").status_code == 400
    signed_in.post(f"/posts/{created}/pin")
    assert "고정글" in signed_in.get(f"/channels/{channel.id}/pins").text
    signed_in.post(f"/posts/{child}/delete")
    signed_in.post(f"/posts/{created}/delete")
    assert "고정글" not in signed_in.get(f"/channels/{channel.id}/pins").text


def test_pinned_list_hides_others_posts_from_write_only_user(space) -> None:
    owner, channel = space
    writer = add_user("writer")
    grant(channel, writer, write="allow")
    author = browser(owner)
    created = write(author, channel, "비밀고정글")
    author.post(f"/posts/{created}/pin")
    assert "비밀고정글" not in browser(writer).get(f"/channels/{channel.id}/pins").text


def test_preview_is_sanitized_and_empty_post_rejected(space) -> None:
    _, channel = space
    signed_in = browser(space[0])
    response = signed_in.post("/preview", data={"body": "**굵게**<script>x</script>"})
    assert "<strong>굵게</strong>" in response.text and "<script" not in response.text
    assert signed_in.post(f"/channels/{channel.id}/posts", data={"body": "  "}).status_code == 400


def test_non_talk_channels_do_not_accept_posts_yet() -> None:
    owner = add_user("owner")
    channel = add_channel(add_group(owner), type="vote")
    grant(channel, owner, **FULL)
    response = browser(owner).post(f"/channels/{channel.id}/posts", data={"body": "x"})
    assert response.status_code == 409


def test_timeline_pagination(space) -> None:
    owner, channel = space

    async def seed() -> None:
        async with SessionLocal() as session:
            session.add_all(
                Post(
                    channel_id=channel.id,
                    author_id=owner.id,
                    body_md=f"글{number}끝",
                    created_at=datetime.now(UTC),
                )
                for number in range(55)
            )
            await session.commit()

    run(seed())
    signed_in = browser(owner)
    page = signed_in.get(f"/channels/{channel.id}").text
    assert "글54끝" in page and "글4끝" not in page and "이전 글 더 보기" in page
    older = signed_in.get(f"/channels/{channel.id}/posts?before=6").text
    assert "글4끝" in older and "이전 글 더 보기" not in older


def test_group_manager_adds_and_orders_channels() -> None:
    manager = add_user("manager")
    group = add_group(manager)
    signed_in = browser(manager)
    for name, kind in (("공지", "talk"), ("지출", "approval")):
        response = signed_in.post(f"/groups/{group.id}/channels", data={"name": name, "type": kind})
        assert response.status_code == 200
    bad = signed_in.post(f"/groups/{group.id}/channels", data={"name": "x", "type": "bad"})
    assert bad.status_code == 400
    moved = signed_in.post(
        f"/groups/{group.id}/types/move", data={"type": "approval", "direction": "up"}
    )
    assert moved.status_code == 200
    page = signed_in.get(f"/groups/{group.id}/settings").text
    assert page.index("지출") < page.index("공지")


def test_navigation_hides_channels_without_access() -> None:
    owner = add_user("owner")
    group = add_group(owner)
    channel = add_channel(group)
    add_channel(group, name="비공개채널")
    grant(channel, owner, **FULL)
    assert "비공개채널" not in browser(owner).get(f"/channels/{channel.id}").text


def test_pinned_summary_hides_markdown_and_stays_escaped(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    created = write(signed_in, channel, "## 제목\n\n**굵게** <b>x</b> & 끝")
    signed_in.post(f"/posts/{created}/pin")
    page = signed_in.get(f"/channels/{channel.id}/pins").text
    assert "제목 굵게" in page and "##" not in page and "**" not in page
    assert "<b>" not in page


def test_latest_page_loads_without_cursor_for_tab_catch_up(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    write(signed_in, channel, "놓친글")
    assert "놓친글" in signed_in.get(f"/channels/{channel.id}/posts").text


def test_markdown_cache_keeps_sanitizing_long_and_repeated_text() -> None:
    from app.core.markdown import CACHE_MAX_LENGTH, render_markdown

    payload = "<script>x</script>"
    assert render_markdown(payload) == render_markdown(payload)
    assert "<script" not in render_markdown(payload + "a" * CACHE_MAX_LENGTH)


@pytest.mark.parametrize(
    ("kind", "path"),
    [("approval", "approvals/new"), ("doc", "docs/new"), ("vote", "polls/new")],
)
def test_authoring_pages_have_preview_toggle(kind: str, path: str) -> None:
    owner = add_user("owner")
    channel = add_channel(add_group(owner), type=kind)
    grant(channel, owner, **FULL)
    page = browser(owner).get(f"/channels/{channel.id}/{path}").text
    # 미리보기는 처음에는 닫혀 있고 단추로 열고 닫는다.
    assert page.count("data-preview-toggle") == 1
    assert 'id="editor-body-preview" class="editor-preview"' in page
    assert "data-preview-pane hidden" in page
    assert 'id="editor-body" name="body"' in page
    assert page.count('class="md-toolbar"') == 1


def test_composer_and_post_edit_have_format_toolbar(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    page = signed_in.get(f"/channels/{channel.id}").text
    assert 'class="md-toolbar"' in page and "data-preview-toggle" in page
    created = write(signed_in, channel, "처음")
    form = signed_in.get(f"/posts/{created}/edit").text
    # 글 고치기도 작성 화면과 같은 편집기를 쓴다. 한 화면에 여럿 열려도 id가 겹치지 않는다.
    assert 'class="md-toolbar"' in form and "data-preview-toggle" in form
    assert f'id="editor-body-{created}" name="body"' in form
    assert "처음</textarea>" in form


def test_channel_move_stays_within_visible_channels_of_same_type(monkeypatch) -> None:
    manager = add_user("manager")
    group = add_group(manager)
    add_channel(group, name="공지", sort_order=1)
    add_channel(group, name="숨은업무", type="work", sort_order=2)
    add_channel(group, name="지출", type="approval", sort_order=3)
    last = add_channel(group, name="잡담", sort_order=4)
    monkeypatch.setattr(get_settings(), "disabled_channel_types", frozenset({"work"}))
    signed_in = browser(manager)
    assert signed_in.post(f"/channels/{last.id}/move", data={"direction": "up"}).status_code == 200
    page = signed_in.get(f"/groups/{group.id}/settings").text
    assert page.index("잡담") < page.index("공지") < page.index("지출")
    assert "숨은업무" not in page


def sidebar_of(signed_in, channel) -> str:
    page = signed_in.get(f"/channels/{channel.id}").text
    return page[page.index('<aside class="sidebar">') : page.index("</aside>")]


def test_type_order_is_per_group_and_shapes_sidebar() -> None:
    manager = add_user("manager")
    group = add_group(manager)
    other = add_group(manager, name="다른그룹")
    talk = add_channel(group, name="공지")
    add_channel(group, name="모음", type="doc")
    add_channel(group, name="숨김없는투표", type="vote")
    other_talk = add_channel(other, name="다른공지")
    add_channel(other, name="다른문서", type="doc")
    grant(group, manager, **FULL)
    grant(other, manager, **FULL)
    signed_in = browser(manager)
    sidebar = sidebar_of(signed_in, talk)
    assert sidebar.index("# 공지") < sidebar.index("# 숨김없는투표") < sidebar.index("# 모음")

    url = f"/groups/{group.id}/types/move"
    assert signed_in.post(url, data={"type": "doc", "direction": "up"}).status_code == 200
    assert signed_in.post(url, data={"type": "doc", "direction": "up"}).status_code == 200
    sidebar = sidebar_of(signed_in, talk)
    assert sidebar.index("# 모음") < sidebar.index("# 공지") < sidebar.index("# 숨김없는투표")
    home = signed_in.get("/").text
    assert home.index("모음") < home.index("공지")
    other_sidebar = sidebar_of(signed_in, other_talk)
    assert other_sidebar.index("# 다른공지") < other_sidebar.index("# 다른문서")

    bad = signed_in.post(url, data={"type": "nope", "direction": "up"})
    assert bad.status_code == 200
    outsider = browser(add_user("outsider"))
    assert outsider.post(url, data={"type": "doc", "direction": "down"}).status_code == 403


# 소통 채널: 기본은 글 카드, 리스트로 바꾸면 목록은 요약 행, 글 전체는 쓰레드 창 맨 위


def as_list(signed_in) -> None:
    assert signed_in.post("/account/talk-view", data={"view": "list"}).status_code == 200


def test_talk_view_defaults_to_card_and_switches_per_user(space) -> None:
    owner, channel = space
    other = add_user("other")
    grant(channel, other, **FULL)
    mine, theirs = browser(owner), browser(other)
    write(mine, channel, "보기 방식 확인")
    page = mine.get(f"/channels/{channel.id}").text
    assert 'class="talk-view"' in page and 'class="post-row' not in page
    assert "compact-timeline" not in page

    switched = mine.post("/account/talk-view", data={"view": "list"})
    assert switched.headers.get("HX-Refresh") == "true"
    page = mine.get(f"/channels/{channel.id}").text
    assert 'class="post-row' in page and "compact-timeline" in page
    # 다른 사람의 보기 방식은 그대로다.
    assert 'class="post-row' not in theirs.get(f"/channels/{channel.id}").text

    assert mine.post("/account/talk-view", data={"view": "card"}).status_code == 200
    assert 'class="post-row' not in mine.get(f"/channels/{channel.id}").text
    assert mine.post("/account/talk-view", data={"view": "nope"}).status_code == 400


def test_talk_list_shows_rows_and_thread_shows_full_post(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    as_list(signed_in)
    post = write(signed_in, channel, "**첫 줄** 요약\n\n둘째 문단")
    reply(signed_in, post)
    page = signed_in.get(f"/channels/{channel.id}").text
    assert 'class="post-row' in page and "답글 1" in page
    assert f'hx-post="/posts/{post}/delete"' not in page and "<strong>첫 줄</strong>" not in page

    thread = signed_in.get(f"/posts/{post}/thread").text
    # 목록의 행과 겹치지 않게 쓰레드 카드에는 글 id와 실시간 이름이 없다.
    assert "<strong>첫 줄</strong>" in thread and "thread-card" in thread
    assert f'id="post-{post}"' not in thread and f'sse-swap="post-{post}"' not in thread
    assert f'hx-post="/posts/{post}/pin"' in thread


def test_talk_root_actions_return_thread_card(space) -> None:
    owner, channel = space
    signed_in = browser(owner)
    as_list(signed_in)
    post = write(signed_in, channel)
    reacted = signed_in.post(f"/posts/{post}/reactions", data={"emoji": "👍"}).text
    assert "thread-card" in reacted and f'id="post-{post}"' not in reacted
    edited = signed_in.post(f"/posts/{post}/edit", data={"body": "고친 본문"}).text
    assert "thread-card" in edited and "고친 본문" in edited


def test_talk_root_event_sends_row_to_list_and_card_to_thread(space) -> None:
    from app.services.delivery import messages_for
    from app.services.realtime import Event

    owner, channel = space
    signed_in = browser(owner)
    as_list(signed_in)
    post = write(signed_in, channel)
    messages = dict(run(messages_for(Event("updated", channel.id, post, owner.id), owner.id)))
    assert 'class="post-row' in messages[f"post-{post}"]
    assert "thread-card" in messages[f"root-{post}"]


def test_reader_without_reply_read_keeps_full_card_in_list(space) -> None:
    owner, channel = space
    write(browser(owner), channel, "카드로 남는 글")
    reader = add_user("reader")
    grant(channel, reader, read="allow", reply_read="deny")
    page = browser(reader).get(f"/channels/{channel.id}").text
    assert "카드로 남는 글" in page and 'class="post-row' not in page and 'class="card' in page


def test_talk_list_shows_new_replies_until_thread_is_opened(space) -> None:
    owner, channel = space
    other = add_user("other")
    grant(channel, other, **FULL)
    mine = browser(owner)
    root = write(mine, channel)
    reply(browser(other), root, "첫째")
    reply(browser(other), root, "둘째")

    def row() -> str:
        return (
            mine.get(f"/channels/{channel.id}")
            .text.split(f'id="post-{root}"')[1]
            .split("</article>")[0]
        )

    assert "💬 답글 2" in row() and "새 2" in row()
    # 쓰레드를 열면 본 것으로 친다.
    assert mine.get(f"/posts/{root}/thread").status_code == 200
    assert "reply-new" not in row()
    reply(browser(other), root, "셋째")
    assert "새 1" in row()
    assert mine.post(f"/posts/{root}/read").status_code == 204
    assert "reply-new" not in row()
