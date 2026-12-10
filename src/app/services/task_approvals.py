"""할 일을 참조해 결재 채널에 결재를 올린다(task_channel.md 7절). 워크플로우와 같은 구조다.

결재 본문에는 올린 시점의 할 일과 하위 할 일 사본이 들어간다. 결재 결과는 할 일 상태를 바꾸지 않고
할 일 쓰레드에 한 줄로 남는다.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.templating import format_time
from app.models import (
    Approval,
    Attachment,
    Channel,
    Post,
    Task,
    TaskApproval,
    TaskApprovalTarget,
    TaskAssignee,
    TaskChange,
    WorkspaceGroup,
)
from app.models.approval import STATUS_LABELS as APPROVAL_LABELS
from app.services.flows import LIVE_APPROVALS
from app.services.tasks import (
    STATUS_LABELS,
    TaskDoc,
    TaskError,
    add_change,
    day_text,
    descendant_ids,
    due_text,
    names,
)

MAX_BODY = 50_000
LONG_BODY = 3_000
# 결재가 끝나 할 일 쓰레드에 남기는 결과.
RESULTS = ("approved", "rejected", "withdrawn", "discarded")


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


async def approval_targets(session: AsyncSession, channel_id: int) -> list[tuple[Channel, bool]]:
    """설정된 결재 채널. 기본 채널이 맨 앞이다."""
    rows = await session.execute(
        select(Channel, TaskApprovalTarget.is_default)
        .join(TaskApprovalTarget, TaskApprovalTarget.target_channel_id == Channel.id)
        .where(
            TaskApprovalTarget.channel_id == channel_id,
            Channel.type.not_in(get_settings().disabled_channel_types),
        )
        .order_by(TaskApprovalTarget.is_default.desc(), Channel.name)
    )
    return [(channel, default) for channel, default in rows]


def may_raise(doc: TaskDoc, user_id: int) -> bool:
    """할 일의 책임자와 담당자. 취소한 할 일은 올리지 않는다(3절 #16)."""
    return doc.task.status != "canceled" and user_id in doc.people


async def live_approval(session: AsyncSession, task_post_id: int) -> TaskApproval | None:
    """임시저장·결재 중·승인 완료·수신 대기인 결재. 한 할 일에 한 건만 둔다."""
    return await session.scalar(
        select(TaskApproval)
        .join(Approval, Approval.id == TaskApproval.approval_id)
        .join(Post, Post.id == Approval.post_id)
        .where(
            TaskApproval.task_post_id == task_post_id,
            Approval.status.in_(LIVE_APPROVALS),
            Post.deleted_at.is_(None),
        )
        .limit(1)
    )


async def check_raise(
    session: AsyncSession, doc: TaskDoc, user_id: int, target_channel_id: int
) -> None:
    if not may_raise(doc, user_id):
        raise TaskError("이 할 일의 책임자와 담당자만 결재를 올릴 수 있습니다.", forbidden=True)
    if await session.get(TaskApprovalTarget, (doc.channel.id, target_channel_id)) is None:
        raise TaskError("이 채널에서 결재를 올릴 수 없는 결재 채널입니다.", forbidden=True)
    if await live_approval(session, doc.post.id) is not None:
        raise TaskError("이미 올린 결재가 있습니다.", stale=True)


@dataclass
class Node:
    task: Task
    post: Post
    level: int
    assignees: list[int]


async def tree_nodes(session: AsyncSession, doc: TaskDoc) -> list[Node]:
    """이 할 일 아래 모든 하위를 트리 순서로. 단계는 채널 기준(1~3)이다."""
    rows = (
        await session.execute(
            select(Task, Post)
            .join(Post, Post.id == Task.post_id)
            .where(Task.post_id.in_(await descendant_ids(session, doc.post.id)))
        )
    ).all()
    by_parent: dict[int, list[tuple[Task, Post]]] = defaultdict(list)
    for task, post in rows:
        by_parent[task.parent_id].append((task, post))
    people: dict[int, list[int]] = defaultdict(list)
    for post_id, user_id in await session.execute(
        select(TaskAssignee.post_id, TaskAssignee.user_id)
        .where(TaskAssignee.post_id.in_([task.post_id for task, _ in rows]))
        .order_by(TaskAssignee.added_at, TaskAssignee.user_id)
    ):
        people[post_id].append(user_id)
    nodes: list[Node] = []

    def walk(parent_id: int) -> None:
        for task, post in sorted(by_parent[parent_id], key=lambda pair: pair[0].post_id):
            nodes.append(Node(task, post, task.depth, people[task.post_id]))
            walk(task.post_id)

    walk(doc.post.id)
    return nodes


async def approval_body(session: AsyncSession, doc: TaskDoc, template: str, at: datetime) -> str:
    """결재 채널의 기본 형식 뒤에 할 일 사본을 붙인다. 답글과 변경 기록은 넣지 않는다."""
    nodes = await tree_nodes(session, doc)
    found = await names(
        session,
        {doc.task.owner_id, *doc.assignees}
        | {node.task.owner_id for node in nodes}
        | {one for node in nodes for one in node.assignees},
    )

    def who(user_ids) -> str:
        return ", ".join(found.get(one, "") for one in user_ids)

    def build(short: bool) -> str:
        body = doc.post.body_md.strip()
        if short and len(body) > LONG_BODY:
            body = body[:LONG_BODY] + " … (원본 참고)"
        lines = [template.rstrip(), "", "---", ""] if template.strip() else []
        lines += [
            f"## {doc.post.title}",
            "",
            f"- **책임자**: {_cell(found.get(doc.task.owner_id, ''))}",
            f"- **담당자**: {_cell(who(doc.assignees))}",
            f"- **시작일**: {day_text(doc.task.start_date)}",
            f"- **기한**: {due_text(doc.task.due_date, doc.task.due_time)}",
            f"- **상태**: {STATUS_LABELS[doc.task.status]}",
            f"- **올린 시점**: {format_time(at)}",
            "",
        ]
        if body:
            lines += ["### 내용", "", body, ""]
        if nodes:
            lines += [
                "### 하위 할 일",
                "",
                "| 단계 | 제목 | 책임자 | 담당자 | 시작일 | 기한 | 상태 | 완료 |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
            for node in nodes:
                title = ("　" * (node.level - doc.task.depth - 1)) + (node.post.title or "")
                lines.append(
                    "| "
                    + " | ".join(
                        [
                            str(node.level),
                            _cell(title),
                            _cell(found.get(node.task.owner_id, "")),
                            _cell(who(node.assignees)),
                            day_text(node.task.start_date) if node.task.start_date else "-",
                            due_text(node.task.due_date, node.task.due_time),
                            STATUS_LABELS[node.task.status]
                            + (" (삭제됨)" if node.post.deleted_at else ""),
                            format_time(node.task.completed_at) or "-",
                        ]
                    )
                    + " |"
                )
            lines.append("")
        lines += ["---", "", f"[원본 할 일](/tasks/{doc.post.id})"]
        return "\n".join(lines)

    text = build(short=False)
    if len(text) > MAX_BODY:
        text = build(short=True)
    return text[:MAX_BODY]


async def approval_files(session: AsyncSession, doc: TaskDoc) -> list[tuple[Attachment, bool]]:
    """그 할 일과 하위 할 일의 첨부. 두 번째 값이 참이면 그 할 일 자신의 첨부다(기본 선택)."""
    ids = [doc.post.id, *await descendant_ids(session, doc.post.id)]
    rows = await session.scalars(
        select(Attachment)
        .where(Attachment.post_id.in_(ids), Attachment.deleted_at.is_(None))
        .order_by(Attachment.post_id != doc.post.id, Attachment.id)
    )
    return [(row, row.post_id == doc.post.id) for row in rows]


@dataclass(frozen=True)
class LinkedApproval:
    post_id: int
    channel_name: str
    status_label: str
    live: bool
    # 사용을 중지한 결재 채널이면 열 수 없으므로 링크를 걸지 않는다.
    open: bool = True


async def linked_approvals(session: AsyncSession, task_post_id: int) -> list[LinkedApproval]:
    rows = await session.execute(
        select(Approval.post_id, Channel.name, Approval.status)
        .join(TaskApproval, TaskApproval.approval_id == Approval.id)
        .join(Post, Post.id == Approval.post_id)
        .join(Channel, Channel.id == Post.channel_id)
        .where(TaskApproval.task_post_id == task_post_id, Post.deleted_at.is_(None))
        .order_by(TaskApproval.approval_id.desc())
    )
    return [
        LinkedApproval(
            post_id,
            channel_name,
            "결재 준비 중" if state == "draft" else APPROVAL_LABELS[state],
            state in LIVE_APPROVALS,
            "approval" not in get_settings().disabled_channel_types,
        )
        for post_id, channel_name, state in rows
    ]


async def changed_since_raise(session: AsyncSession, doc: TaskDoc) -> bool:
    """살아 있는 결재를 올린 뒤 할 일이나 하위가 바뀌었는지. 사본과 달라졌음을 알린다."""
    live = await live_approval(session, doc.post.id)
    if live is None:
        return False
    ids = [doc.post.id, *await descendant_ids(session, doc.post.id)]
    edited = await session.scalar(
        select(func.count())
        .select_from(Post)
        .where(Post.id.in_(ids), Post.edited_at > live.created_at)
    )
    changed = await session.scalar(
        select(func.count())
        .select_from(TaskChange)
        .where(
            TaskChange.post_id.in_(ids),
            TaskChange.created_at > live.created_at,
            TaskChange.field.not_in(("approval", "approval_result")),
        )
    )
    return bool(edited or changed)


async def note_raised(
    session: AsyncSession, doc: TaskDoc, approval: Approval, channel: Channel, actor_id: int
) -> None:
    session.add(
        TaskApproval(approval_id=approval.id, task_post_id=doc.post.id, created_by=actor_id)
    )
    add_change(session, doc.post.id, actor_id, "approval", None, f"# {channel.name}")


async def note_result(
    session: AsyncSession, approval: Approval, actor_id: int
) -> tuple[int, int] | None:
    """결재가 끝나면 원본 할 일 쓰레드에 남긴다. 할 일의 (채널, 글) 번호를 돌려준다."""
    if approval.status not in RESULTS:
        return None
    row = await session.execute(
        select(TaskApproval.task_post_id, Post.channel_id)
        .join(Post, Post.id == TaskApproval.task_post_id)
        .where(TaskApproval.approval_id == approval.id)
    )
    found = row.first()
    if found is None:
        return None
    task_post_id, channel_id = found
    target = await session.scalar(
        select(Channel.name)
        .join(Post, Post.channel_id == Channel.id)
        .where(Post.id == approval.post_id)
    )
    add_change(
        session,
        task_post_id,
        actor_id,
        "approval_result",
        f"# {target}",
        APPROVAL_LABELS[approval.status],
    )
    return channel_id, task_post_id


async def task_sources(session: AsyncSession, approval_ids: list[int]) -> dict[int, int]:
    """결재 번호마다 바탕이 된 할 일의 글 번호."""
    if not approval_ids:
        return {}
    rows = await session.execute(
        select(TaskApproval.approval_id, TaskApproval.task_post_id).where(
            TaskApproval.approval_id.in_(approval_ids)
        )
    )
    return dict(rows.all())


async def target_settings(session: AsyncSession, channel: Channel) -> dict:
    chosen = await approval_targets(session, channel.id)
    taken = {row.id for row, _ in chosen}
    choices = (
        await session.execute(
            select(Channel, WorkspaceGroup.name)
            .join(WorkspaceGroup, WorkspaceGroup.id == Channel.group_id)
            .where(
                Channel.type == "approval",
                Channel.type.not_in(get_settings().disabled_channel_types),
                WorkspaceGroup.archived_at.is_(None),
            )
            .order_by(WorkspaceGroup.sort_order, WorkspaceGroup.id, Channel.sort_order, Channel.id)
        )
    ).all()
    # task_inbox는 tasks·notify를 부른다. 채널 설정 화면만 쓰므로 여기서 부른다.
    from app.services.task_inbox import orphan_tasks

    return {
        "task_targets": chosen,
        "task_target_choices": [(row, name) for row, name in choices if row.id not in taken],
        "task_orphans": [
            row
            for row in await orphan_tasks(session, [channel.group_id])
            if row.channel.id == channel.id
        ],
    }
