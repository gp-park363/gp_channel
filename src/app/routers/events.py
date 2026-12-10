import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from app.core.db import SessionLocal
from app.core.deps import LoginRequired
from app.models import User
from app.services.delivery import count_state, messages_for, still_allowed
from app.services.login import session_valid
from app.services.realtime import hub

router = APIRouter(tags=["events"], include_in_schema=False)

HEARTBEAT_SECONDS = 15


async def uninterrupted[T](work: Awaitable[T]) -> T:
    """탭을 닫아 연결이 끊겨도 진행 중인 짧은 조회는 끝낸다. DB 연결이 강제로 닫히지 않는다."""
    with CancelScope(shield=True):
        return await work


def format_event(name: str, html: str) -> str:
    data = "\n".join(f"data: {line}" for line in html.splitlines())
    return f"event: {name}\n{data}\n\n"


async def stream(user_id: int, channel_id: int, version: int | None = None) -> AsyncGenerator[str]:
    queue = hub.subscribe(channel_id)
    try:
        yield ": connected\n\n"
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
            except TimeoutError:
                # 로드밸런서가 연결을 끊지 않게 하고, 권한 회수도 이때 다시 확인한다.
                if not await uninterrupted(still_allowed(user_id, channel_id, version)):
                    return
                yield ": ping\n\n"
                continue
            if event is None:
                return
            messages = await uninterrupted(messages_for(event, user_id))
            if messages is None:
                return
            for name, html in messages:
                yield format_event(name, html)
    finally:
        hub.unsubscribe(channel_id, queue)


async def count_stream(user_id: int, version: int | None = None) -> AsyncGenerator[str]:
    """내 할 일 개수와 채널별 새 글 수를 보낸다. 접속하면 바로 한 번 보내고, 바뀌면 다시 보낸다."""
    queue = hub.subscribe_user(user_id)
    sent_todo: int | None = None
    sent_unread: str | None = None
    sent_mail: int | None = None
    sent_activity: int | None = None
    sent_suggest: int | None = None
    sent_suggest_activity: str | None = None
    sent_edoc: int | None = None
    sent_edoc_activity: str | None = None
    try:
        while True:
            state = await uninterrupted(count_state(user_id, version))
            if state is None:
                return
            hub.watch(queue, state.watched)
            unread = json.dumps(state.unread, sort_keys=True)
            changed = False
            if state.todo != sent_todo:
                sent_todo = state.todo
                changed = True
                yield format_event("counts", str(state.todo))
            if unread != sent_unread:
                sent_unread = unread
                changed = True
                yield format_event("unread", unread)
            if state.mail != sent_mail:
                sent_mail = state.mail
                changed = True
                yield format_event("mail", str(state.mail))
            if state.mail_activity != sent_activity:
                sent_activity = state.mail_activity
                changed = True
                yield format_event("mail-activity", str(state.mail_activity))
            if state.suggest != sent_suggest:
                sent_suggest = state.suggest
                changed = True
                yield format_event("suggest", str(state.suggest))
            if state.suggest_activity != sent_suggest_activity:
                sent_suggest_activity = state.suggest_activity
                changed = True
                yield format_event("suggest-activity", state.suggest_activity)
            if state.edoc != sent_edoc:
                sent_edoc = state.edoc
                changed = True
                yield format_event("edoc", str(state.edoc))
            if state.edoc_activity != sent_edoc_activity:
                sent_edoc_activity = state.edoc_activity
                changed = True
                yield format_event("edoc-activity", state.edoc_activity)
            if not changed:
                yield ": ping\n\n"
            try:
                if await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS) is None:
                    return
            except TimeoutError:
                # 권한이 바뀌어도 개수가 달라지므로 신호가 없어도 다시 센다.
                continue
    finally:
        hub.unsubscribe_user(user_id, queue)


async def signed_in(request: Request) -> tuple[int, int]:
    """응답이 오래 유지되므로 DB 세션 의존성 대신 짧게 확인하고 연결을 돌려준다."""
    user_id = request.session.get("user_id")
    if not user_id:
        raise LoginRequired
    async with SessionLocal() as session:
        user = await session.get(User, user_id)
        if user is None or not user.is_active or not session_valid(request.session, user):
            raise LoginRequired
        return user.id, user.session_version


@router.get("/events/me")
async def my_events(request: Request) -> StreamingResponse:
    user_id, version = await signed_in(request)
    return StreamingResponse(
        count_stream(user_id, version),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/events/{channel_id}")
async def events(channel_id: int, request: Request) -> StreamingResponse:
    """응답이 오래 유지되므로 DB 세션 의존성을 쓰지 않고 필요할 때만 연결을 빌린다."""
    user_id, version = await signed_in(request)
    if not await still_allowed(user_id, channel_id, version):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "채널을 찾을 수 없습니다.")
    return StreamingResponse(
        stream(user_id, channel_id, version),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
