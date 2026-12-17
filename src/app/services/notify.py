"""알림을 대기열에 넣고, 보내기 직전에 아직 보낼 일인지 판정한다(notification.md 3·5절).

업무 처리는 enqueue만 부른다. 같은 트랜잭션에서 넣으므로 롤백되면 나가지 않는다.
보낼 내용에는 종류와 채널명만 싣는다. 제목, 본문, 보낸 사람은 싣지 않는다.
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Approval,
    ApprovalReference,
    ApprovalReview,
    ApprovalStep,
    Channel,
    Edoc,
    EdocHandoff,
    EdocReference,
    EdocStep,
    EventAttendee,
    FlowItem,
    FlowTask,
    MentionAck,
    Post,
    PushOutbox,
    PushPreference,
    ScheduleEvent,
    Task,
    TaskAssignee,
    User,
)
from app.services import push
from app.services.approvals import can_approve
from app.services.permissions import Authorizer, is_closed
from app.services.realtime import NOTIFY_CHANNEL


@dataclass(frozen=True)
class Kind:
    title: str
    # 알림 설정에서 켜고 끄는 묶음
    group: str
    # 한 트랜잭션에서 같은 사람에게 같은 글로 겹치면 큰 쪽 하나만 보낸다.
    priority: int


KINDS = {
    "approval_turn": Kind("결재 차례입니다", "approval", 90),
    "flow_turn": Kind("워크플로우 차례입니다", "flow", 90),
    "flow_returned": Kind("보완 요청이 왔습니다", "flow", 85),
    "edoc_turn": Kind("결재 차례입니다", "approval", 90),
    "edoc_result": Kind("결재가 끝났습니다", "approval_result", 70),
    "edoc_receive": Kind("접수할 문서가 왔습니다", "approval", 80),
    "edoc_returned": Kind("보낸 문서가 반송되었습니다", "approval_result", 75),
    "edoc_done": Kind("신청한 문서의 처리가 끝났습니다", "approval_result", 60),
    "edoc_reference": Kind("참조 문서가 왔습니다", "approval_reference", 30),
    "approval_review": Kind("검토 요청이 왔습니다", "approval", 80),
    "approval_result": Kind("결재가 끝났습니다", "approval_result", 70),
    "flow_result": Kind("워크플로우가 끝났습니다", "flow_result", 70),
    "mention_again": Kind("다시 확인해 주세요", "mention", 60),
    "mention": Kind("읽음 확인 요청이 왔습니다", "mention", 50),
    "task_review": Kind("완료 요청이 왔습니다", "task", 88),
    "task_returned": Kind("완료 요청이 되돌아왔습니다", "task", 87),
    "task_assigned": Kind("할 일을 맡게 되었습니다", "task", 80),
    "task_owner": Kind("할 일의 책임자가 되었습니다", "task", 79),
    "event_canceled": Kind("일정이 취소되었습니다", "event", 66),
    "event_changed": Kind("일정이 바뀌었습니다", "event", 65),
    "event_invited": Kind("일정에 초대되었습니다", "event", 64),
    "task_done": Kind("할 일이 완료되었습니다", "task_done", 40),
    "task_digest": Kind("할 일과 일정 모아 보기", "task_digest", 10),
    "mail": Kind("새 메일이 왔습니다", "mail", 45),
    "mail_reply": Kind("회신이 왔습니다", "mail", 42),
    "approval_reference": Kind("참조 문서가 왔습니다", "approval_reference", 30),
    "approval_receiving": Kind("수신 대기 문서가 왔습니다", "approval_receiving", 20),
}

# 알림 설정 화면의 순서. (묶음, 이름, 설명, 기본값)
GROUPS = [
    ("mention", "멘션", "@멘션과 다시 확인 요청", True),
    ("approval", "결재 차례·검토", "승인할 차례, 검토 요청", True),
    ("approval_result", "결재 결과", "내가 올린 결재의 승인·반려·폐기", True),
    ("flow", "워크플로우 차례·보완", "처리할 차례, 보완 요청", True),
    ("flow_result", "워크플로우 결과", "내가 등록한 건의 완료·반려·폐기", True),
    (
        "task",
        "할 일 배정·완료 요청",
        "할 일을 맡음, 책임자가 됨, 완료 요청이 옴, 완료 요청이 되돌아옴",
        True,
    ),
    (
        "task_digest",
        "할 일·일정 모아 보기",
        "오전 8시 기한 지남·오늘까지·오늘 일정, 오후 1시 오늘까지·내일까지·내일 일정",
        True,
    ),
    ("event", "일정 초대·변경", "일정에 초대됨, 일시·장소가 바뀜, 취소됨", True),
    ("mail", "메일", "새 메일, 회신", True),
    ("task_done", "할 일 완료", "내가 맡은 할 일을 책임자가 완료함", False),
    ("approval_reference", "참조 문서", "참조자로 지정됨", False),
    ("approval_receiving", "수신 대기", "수신 채널에 문서가 옴. 받을 사람이 많을 수 있다", False),
]
DEFAULTS = {group: default for group, _, _, default in GROUPS}


async def enqueue(
    session: AsyncSession,
    kind: str,
    post_id: int,
    user_ids: Iterable[int],
    actor_id: int | None,
) -> None:
    """본인의 행동은 본인에게 알리지 않는다. 알림을 끈 서버에서는 쌓지 않는다."""
    ids = sorted(set(user_ids) - {actor_id})
    if not ids or not push.enabled():
        return
    txid = await session.scalar(select(func.txid_current()))
    statement = insert(PushOutbox).values(
        [
            {
                "user_id": user_id,
                "kind": kind,
                "post_id": post_id,
                "actor_id": actor_id,
                "dedupe_key": f"{post_id}:{user_id}:{txid}",
                "attempts": 0,
            }
            for user_id in ids
        ]
    )
    excluded = statement.excluded
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[PushOutbox.dedupe_key],
            set_={
                "kind": case(
                    (_priority(excluded.kind) > _priority(PushOutbox.kind), excluded.kind),
                    else_=PushOutbox.kind,
                )
            },
        )
    )
    # 커밋될 때 발송 작업을 깨운다.
    await session.execute(select(func.pg_notify(NOTIFY_CHANNEL, json.dumps({"push": 1}))))


def _priority(column):
    return case({name: kind.priority for name, kind in KINDS.items()}, value=column, else_=0)


async def enabled_for(session: AsyncSession, user_id: int, group: str) -> bool:
    value = await session.scalar(
        select(PushPreference.enabled).where(
            PushPreference.user_id == user_id, PushPreference.kind == group
        )
    )
    return DEFAULTS.get(group, False) if value is None else value


async def preferences(session: AsyncSession, user_id: int) -> dict[str, bool]:
    rows = dict(
        (
            await session.execute(
                select(PushPreference.kind, PushPreference.enabled).where(
                    PushPreference.user_id == user_id
                )
            )
        ).all()
    )
    return {group: rows.get(group, default) for group, default in DEFAULTS.items()}


@dataclass(frozen=True)
class Decision:
    message: dict[str, str] | None
    # 보내지 않는 까닭. 대기열에 남겨 확인할 수 있게 한다.
    reason: str = ""


def skip(reason: str) -> Decision:
    return Decision(None, reason)


async def decide(session: AsyncSession, row: PushOutbox) -> Decision:
    """보내기 직전의 판정. 그 사이 처리했거나 권한을 잃었으면 보내지 않는다."""
    kind = KINDS.get(row.kind)
    if kind is None:
        return skip("unknown")
    user = await session.get(User, row.user_id)
    if user is None or not user.is_active:
        return skip("inactive")
    if not await enabled_for(session, user.id, kind.group):
        return skip("off")
    if row.kind == "task_digest":
        return await decide_digest(session, row, user)
    post = await session.get(Post, row.post_id)
    if post is None or post.deleted_at is not None:
        return skip("deleted")
    channel = await session.get(Channel, post.channel_id)
    if channel is None or is_closed(channel):
        return skip("closed")
    parent = await session.get(Post, post.parent_post_id) if post.parent_post_id else None
    # post_views는 워크플로우 화면을 거쳐 flows를 부른다. flows가 이 모듈을 부르므로 여기서 부른다.
    from app.services.post_views import can_view_any

    access = await Authorizer(session, user).post_access(channel, post, parent)
    if not can_view_any(access, post, parent, user.id):
        return skip("no_access")
    if not await still_pending(session, row.kind, post, user.id):
        return skip("done")
    return Decision(
        {
            "title": kind.title,
            "body": channel.name,
            "tag": f"{row.kind}-{post.id}",
            "url": url_for(row.kind, post.id),
        }
    )


async def decide_digest(session: AsyncSession, row: PushOutbox, user: User) -> Decision:
    """모아 보기는 보내기 직전에 다시 센다. 그 사이 다 끝냈으면 보내지 않는다."""
    # task_inbox는 tasks를 거쳐 이 모듈을 부른다. 여기서 불러 순환을 피한다.
    from app.services.task_inbox import digest_for, digest_slot

    slot = digest_slot(row.dedupe_key)
    digest = await digest_for(session, user, slot, datetime.now(UTC))
    if digest.empty:
        return skip("done")
    return Decision(
        {"title": digest.title, "body": digest.body, "tag": f"task_digest-{slot}", "url": "/todo"}
    )


def url_for(kind: str, post_id: int) -> str:
    if kind.startswith("task_"):
        return f"/tasks/{post_id}"
    if kind.startswith("event_"):
        return f"/schedule/{post_id}"
    if kind.startswith("approval_"):
        return f"/approvals/{post_id}"
    if kind.startswith("edoc_"):
        return f"/edoc/{post_id}"
    if kind.startswith("flow_"):
        return f"/flows/{post_id}"
    if kind == "mail":
        return f"/mail/{post_id}"
    # 답글이면 원글 화면으로, 결재·워크플로우 글이면 그 화면으로 옮겨 준다.
    return f"/posts/{post_id}"


async def still_pending(session: AsyncSession, kind: str, post: Post, user_id: int) -> bool:
    if kind in ("mention", "mention_again"):
        return bool(
            await session.scalar(
                select(MentionAck.post_id).where(
                    MentionAck.post_id == post.id,
                    MentionAck.user_id == user_id,
                    MentionAck.acked_at.is_(None),
                )
            )
        )
    if kind.startswith("mail"):
        # 볼 수 있는지는 decide가 이미 판정했다. 발송 취소한 메일은 거기서 빠진다.
        return True
    if kind.startswith("approval_"):
        approval = await session.scalar(select(Approval).where(Approval.post_id == post.id))
        return approval is not None and await approval_pending(session, kind, approval, user_id)
    if kind.startswith("edoc_"):
        return await edoc_pending(session, kind, post.id, user_id)
    if kind.startswith("task_"):
        return await task_pending(session, kind, post, user_id)
    if kind.startswith("event_"):
        return await event_pending(session, kind, post, user_id)
    item = await session.scalar(select(FlowItem).where(FlowItem.post_id == post.id))
    if item is None:
        return False
    if kind == "flow_turn":
        return item.status == "in_progress" and bool(
            await session.scalar(
                select(FlowTask.id).where(
                    FlowTask.item_id == item.id,
                    FlowTask.round == item.round,
                    FlowTask.step_no == item.current_step,
                    FlowTask.assignee_id == user_id,
                    FlowTask.status == "waiting",
                )
            )
        )
    if kind == "flow_returned":
        return item.status == "returned" and item.registrant_id == user_id
    return item.status in ("done", "rejected", "discarded")


async def approval_pending(
    session: AsyncSession, kind: str, approval: Approval, user_id: int
) -> bool:
    if kind == "approval_turn":
        steps = list(
            await session.scalars(
                select(ApprovalStep).where(ApprovalStep.approval_id == approval.id)
            )
        )
        reviews = list(
            await session.scalars(
                select(ApprovalReview).where(ApprovalReview.approval_id == approval.id)
            )
        )
        return bool(steps) and can_approve(approval, steps, reviews, user_id)
    if kind == "approval_review":
        return approval.status == "in_progress" and bool(
            await session.scalar(
                select(ApprovalReview.reviewer_id).where(
                    ApprovalReview.approval_id == approval.id,
                    ApprovalReview.reviewer_id == user_id,
                    ApprovalReview.result.is_(None),
                )
            )
        )
    if kind == "approval_reference":
        return approval.status != "draft" and bool(
            await session.scalar(
                select(ApprovalReference.user_id).where(
                    ApprovalReference.approval_id == approval.id,
                    ApprovalReference.user_id == user_id,
                    ApprovalReference.read_at.is_(None),
                )
            )
        )
    if kind == "approval_receiving":
        return approval.status == "receiving"
    return approval.status in ("approved", "rejected", "discarded")


async def edoc_pending(session: AsyncSession, kind: str, post_id: int, user_id: int) -> bool:
    edoc = await session.get(Edoc, post_id)
    if edoc is None:
        return False
    if kind == "edoc_turn":
        return edoc.status == "in_progress" and bool(
            await session.scalar(
                select(EdocStep.id).where(
                    EdocStep.post_id == post_id,
                    EdocStep.step_no == edoc.current_step,
                    EdocStep.user_id == user_id,
                    EdocStep.status == "waiting",
                )
            )
        )
    if kind == "edoc_reference":
        row = await session.get(EdocReference, (post_id, user_id))
        return row is not None and row.read_at is None
    if kind in ("edoc_receive", "edoc_returned", "edoc_done"):
        row = await session.scalar(
            select(EdocHandoff)
            .where(EdocHandoff.post_id == post_id)
            .order_by(EdocHandoff.id.desc())
            .limit(1)
        )
        if row is None:
            return False
        if kind == "edoc_receive":
            return row.status == "waiting" or (
                row.status == "processing" and row.assignee_id == user_id
            )
        if kind == "edoc_returned":
            return row.status == "returned"
        return row.status == "done" and row.seen_at is None
    return edoc.status in ("approved", "rejected") and edoc.result_seen_at is None


async def task_pending(session: AsyncSession, kind: str, post: Post, user_id: int) -> bool:
    task = await session.get(Task, post.id)
    if task is None:
        return False
    assigned = bool(
        await session.scalar(
            select(TaskAssignee.user_id).where(
                TaskAssignee.post_id == post.id, TaskAssignee.user_id == user_id
            )
        )
    )
    if kind == "task_review":
        return task.status == "review" and task.owner_id == user_id
    if kind == "task_returned":
        return task.status == "doing" and assigned
    if kind == "task_assigned":
        return task.status in ("todo", "doing") and assigned
    if kind == "task_owner":
        return task.status in ("todo", "doing", "review") and task.owner_id == user_id
    return task.status == "done"


async def event_pending(session: AsyncSession, kind: str, post: Post, user_id: int) -> bool:
    event = await session.get(ScheduleEvent, post.id)
    if event is None:
        return False
    if kind == "event_canceled":
        return event.canceled_at is not None
    invited = await session.get(EventAttendee, (post.id, user_id))
    return invited is not None and event.canceled_at is None and event.ends_at > datetime.now(UTC)
