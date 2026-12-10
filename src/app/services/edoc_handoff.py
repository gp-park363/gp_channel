"""승인된 결재 문서를 다른 부서에 전달하기(edoc_channel.md 4.4절, 6절).

보낼 때마다 행이 하나씩 생기고, 마지막 행이 지금 상태다.
문서 행(edoc)을 잠근 뒤에 부른다.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    EDOC_HANDOFF_STATUSES,
    EDOC_STATUSES,
    Department,
    DepartmentReceiver,
    Edoc,
    EdocForm,
    EdocFormVersion,
    EdocHandoff,
    EdocHandoffTarget,
    Post,
    User,
)
from app.services import notify
from app.services.audit import record_audit
from app.services.edoc_rules import EdocError
from app.services.org import HeadFinder, team_ids
from app.services.permissions import edoc_participants
from app.services.realtime import publish_counts

COMMENT_LENGTH = 1000


async def handoffs(session: AsyncSession, post_id: int) -> list[EdocHandoff]:
    return list(
        await session.scalars(
            select(EdocHandoff)
            .where(EdocHandoff.post_id == post_id)
            .order_by(EdocHandoff.id)
            .execution_options(populate_existing=True)
        )
    )


async def current(session: AsyncSession, post_id: int) -> EdocHandoff | None:
    rows = await handoffs(session, post_id)
    return rows[-1] if rows else None


async def head_of(session: AsyncSession, department_id: int) -> int | None:
    return (await HeadFinder.load(session)).find(department_id, 0)[0]


async def default_receivers(session: AsyncSession, department_id: int) -> set[int]:
    """기본 접수자. 없으면 부서장이 받는다."""
    chosen = set(
        await session.scalars(
            select(DepartmentReceiver.user_id).where(
                DepartmentReceiver.department_id == department_id
            )
        )
    )
    chosen &= await team_ids(session, department_id)
    if chosen:
        return chosen
    head = await head_of(session, department_id)
    return {head} if head else set()


def choices(setting: Mapping, departments: list[Department]) -> list[Department]:
    """기안자가 고를 수 있는 접수 부서. 양식에 고정했으면 하나뿐이다."""
    if setting["assign"] == "pick" and not setting["departments"]:
        return departments
    return [row for row in departments if row.id in setting["departments"]]


async def check_plan(
    session: AsyncSession, setting: Mapping, plan: Mapping
) -> tuple[int, set[int]]:
    """접수 부서와 접수자. 고른 접수자가 없으면 기본 접수자다."""
    department_id = plan.get("department_id")
    if setting["assign"] == "fixed":
        department_id = setting["departments"][0]
    elif department_id is None:
        raise EdocError("접수 부서를 골라 주세요.")
    elif setting["departments"] and department_id not in setting["departments"]:
        raise EdocError("고를 수 없는 접수 부서입니다.")
    department = await session.get(Department, department_id)
    if department is None:
        raise EdocError("접수 부서가 없습니다. 다시 골라 주세요.")
    people = set(plan.get("people") or []) if setting["pick_person"] else set()
    if people - await team_ids(session, department_id):
        raise EdocError("접수자는 접수 부서의 활성 팀원이어야 합니다.")
    people = people or await default_receivers(session, department_id)
    if not people:
        raise EdocError(
            f"{department.name}에 접수자나 부서장이 없습니다. 관리자에게 지정을 요청해 주세요."
        )
    return department_id, people


def _audit(session: AsyncSession, row: EdocHandoff, actor_id: int, action: str, **detail) -> None:
    record_audit(
        session,
        actor_id=actor_id,
        action=f"edoc.{action}",
        target_type="edoc",
        target_id=row.post_id,
        department_id=row.department_id,
        **detail,
    )


async def announce(session: AsyncSession, post_id: int, extra=()) -> None:
    """문서를 보는 사람들에게 알린다. 앞 문서의 화면에도 이 문서의 상태가 나온다."""
    await session.flush()
    people, seen = set(extra), set()
    current_id: int | None = post_id
    while current_id is not None and current_id not in seen:
        seen.add(current_id)
        people |= await edoc_participants(session, current_id)
        edoc = await session.get(Edoc, current_id)
        current_id = edoc.previous_post_id if edoc else None
    await publish_counts(session, people)


async def start(session: AsyncSession, edoc: Edoc, setting: Mapping, actor_id: int) -> None:
    """승인된 문서를 보낸다. 그 사이 접수자가 없어졌으면 기안자에게 돌려보낸다."""
    plan = edoc.plan.get("handoff") or {}
    row = EdocHandoff(post_id=edoc.post_id, kind=setting["kind"], status="waiting")
    try:
        row.department_id, people = await check_plan(session, setting, plan)
    except EdocError as error:
        fixed = setting["departments"][0] if setting["assign"] == "fixed" else None
        row.department_id = fixed or plan.get("department_id")
        if await session.get(Department, row.department_id or 0) is None:
            row.department_id = None
        row.status, row.comment = "returned", f"보내지 못했습니다. {error}"
        row.closed_at = datetime.now(UTC)
        people = set()
    session.add(row)
    await session.flush()
    session.add_all(EdocHandoffTarget(handoff_id=row.id, user_id=one) for one in people)
    await session.flush()
    if people:
        _audit(session, row, actor_id, "send", receivers=sorted(people))
        await notify.enqueue(session, "edoc_receive", edoc.post_id, people, actor_id)
    else:
        await notify.enqueue(session, "edoc_returned", edoc.post_id, [edoc.drafter_id], None)
    await announce(session, edoc.post_id)


# 할 수 있는 일 ---------------------------------------------------------------------------------


@dataclass
class HandoffView:
    """문서 화면의 전달 칸."""

    row: EdocHandoff
    status: str
    department: str
    receivers: list[str] = field(default_factory=list)
    assignee: str = ""
    history: list[EdocHandoff] = field(default_factory=list)
    can_accept: bool = False
    can_return: bool = False
    can_finish: bool = False
    can_transfer: bool = False
    # 함께 받은 다른 사람이 이미 접수했다.
    taken: bool = False
    # 연계 결재에서 다음 문서를 기안한다. 쓰던 임시저장이 있으면 그 번호가 draft_id다.
    can_next: bool = False
    draft_id: int | None = None
    # 반려·회수된 내 다음 문서. 새로 기안하지 않고 이것을 고쳐서 다시 올린다.
    revise_id: int | None = None
    next_form: str = ""
    # 기안자가 다시 보내거나 종료한다.
    can_resend: bool = False


async def _targets(session: AsyncSession, row: EdocHandoff) -> dict[int, User]:
    users = await session.scalars(
        select(User)
        .join(EdocHandoffTarget, EdocHandoffTarget.user_id == User.id)
        .where(EdocHandoffTarget.handoff_id == row.id)
        .order_by(User.name, User.id)
    )
    return {user.id: user for user in users}


async def _followers(session: AsyncSession, post_id: int) -> list[Edoc]:
    """이 문서에서 이어 쓴 다음 문서들. 지운 임시저장은 뺀다."""
    return list(
        await session.scalars(
            select(Edoc)
            .join(Post, Post.id == Edoc.post_id)
            .where(Edoc.previous_post_id == post_id, Post.deleted_at.is_(None))
            .order_by(Edoc.post_id)
            .execution_options(populate_existing=True)
        )
    )


async def next_form(session: AsyncSession, edoc: Edoc) -> EdocForm | None:
    """이 문서의 판이 정한 다음 양식."""
    version = await session.get(EdocFormVersion, edoc.version_id)
    setting = version.definition.get("handoff")
    if not setting or setting["kind"] != "next":
        return None
    return await session.get(EdocForm, setting["next_form_id"])


async def may_continue(session: AsyncSession, previous_id: int, user_id: int) -> bool:
    """이 사람이 앞 문서를 이어 다음 문서를 올릴 수 있는가. 다음 문서는 하나만 진행한다."""
    row = await current(session, previous_id)
    return (
        row is not None
        and row.kind == "next"
        and row.status == "processing"
        and row.assignee_id == user_id
        and not any(
            one.status in ("in_progress", "approved")
            for one in await _followers(session, previous_id)
        )
    )


async def check_continue(session: AsyncSession, edoc: Edoc) -> None:
    """다음 문서를 상신하기 전에 앞 문서를 잠그고 이어도 되는지 본다."""
    if edoc.previous_post_id is None:
        return
    await session.get(Edoc, edoc.previous_post_id, with_for_update=True, populate_existing=True)
    if not await may_continue(session, edoc.previous_post_id, edoc.drafter_id):
        raise EdocError(
            "앞 문서가 반송되었거나 다른 사람이 이어 가고 있어 상신할 수 없습니다.", stale=True
        )


async def complete_previous(session: AsyncSession, edoc: Edoc, actor_id: int) -> None:
    """다음 문서가 승인되면 앞 문서의 전달이 끝난다."""
    if edoc.previous_post_id is None:
        return
    previous = await session.get(
        Edoc, edoc.previous_post_id, with_for_update=True, populate_existing=True
    )
    row = await current(session, previous.post_id)
    if row is None or row.status != "processing":
        return
    row.status = "done"
    row.closed_at = datetime.now(UTC)
    row.closed_by = row.assignee_id
    if previous.drafter_id in (actor_id, row.assignee_id):
        row.seen_at = row.closed_at
    _audit(session, row, actor_id, "finish")
    await session.flush()
    await notify.enqueue(session, "edoc_done", previous.post_id, [previous.drafter_id], actor_id)
    await announce(session, previous.post_id)


# 묶음의 진행 -----------------------------------------------------------------------------------


@dataclass
class ChainItem:
    """묶음에 속한 문서 하나. post_id는 볼 수 있을 때만 채운다."""

    name: str
    status: str
    post_id: int | None = None
    is_current: bool = False
    # 아직 쓰지 않은 다음 양식
    planned: bool = False


async def chain(session: AsyncSession, edoc: Edoc, readable) -> list[ChainItem]:
    """첫 문서부터 이어진 순서. readable(번호)은 그 문서를 볼 수 있는지 알려 준다."""
    root, seen = edoc, {edoc.post_id}
    while root.previous_post_id is not None and root.previous_post_id not in seen:
        seen.add(root.previous_post_id)
        root = await session.get(Edoc, root.previous_post_id)
    items: list[ChainItem] = []
    last = root

    async def walk(one: Edoc) -> None:
        nonlocal last
        version = await session.get(EdocFormVersion, one.version_id)
        sent = await current(session, one.post_id)
        status = "작성 중" if one.status == "draft" else EDOC_STATUSES[one.status]
        if sent is not None and one.status == "approved":
            status += f" · {EDOC_HANDOFF_STATUSES[sent.status]}"
        items.append(
            ChainItem(
                version.definition["name"],
                status,
                one.post_id if await readable(one.post_id) else None,
                one.post_id == edoc.post_id,
            )
        )
        if one.status in ("draft", "in_progress", "approved"):
            last = one
        for child in await _followers(session, one.post_id):
            await walk(child)

    await walk(root)
    # 앞으로 이어질 양식. 전달을 종료했으면 더 이어지지 않는다.
    sent = await current(session, last.post_id)
    form = None
    if last.status in ("draft", "in_progress", "approved") and (
        sent is None or sent.status not in ("done", "ended")
    ):
        form = await next_form(session, last)
    known: set[int] = set()
    while form is not None and form.id not in known:
        known.add(form.id)
        items.append(ChainItem(form.name, "예정", planned=True))
        version = await published_form_version(session, form.id)
        setting = version.definition.get("handoff") if version else None
        following = setting.get("next_form_id") if setting else None
        form = await session.get(EdocForm, following) if following else None
    return items if len(items) > 1 else []


async def published_form_version(session: AsyncSession, form_id: int) -> EdocFormVersion | None:
    return await session.scalar(
        select(EdocFormVersion)
        .where(EdocFormVersion.form_id == form_id, EdocFormVersion.version.is_not(None))
        .order_by(EdocFormVersion.version.desc())
        .limit(1)
    )


async def view(session: AsyncSession, edoc: Edoc, user_id: int) -> HandoffView | None:
    rows = await handoffs(session, edoc.post_id)
    if not rows:
        return None
    row = rows[-1]
    targets = await _targets(session, row)
    department = await session.get(Department, row.department_id) if row.department_id else None
    assignee = await session.get(User, row.assignee_id) if row.assignee_id else None
    head = await head_of(session, row.department_id) if row.department_id else None
    waiting, processing = row.status == "waiting", row.status == "processing"
    receives = user_id in targets or user_id == head
    mine = processing and row.assignee_id == user_id
    # 누군가 접수한 뒤에는 그 사람만 처리한다. 부서장은 담당자를 바꿀 수 있고,
    # 담당자가 비활성이면 대신 반송할 수 있다.
    leads = processing and user_id == head
    # 받을 사람이 모두 비활성이 되어 아무도 처리할 수 없는 경우
    stuck = head is None and (
        (waiting and not any(one.is_active for one in targets.values()))
        or (processing and not assignee.is_active)
    )
    linked = row.kind == "next"
    followers = await _followers(session, row.post_id) if linked else []
    # 다음 문서가 결재 중이면 끝날 때까지 기다린다.
    busy = any(one.status == "in_progress" for one in followers)
    drafts = [
        one.post_id for one in followers if one.status == "draft" and one.drafter_id == user_id
    ]
    closed = [
        one.post_id
        for one in followers
        if one.status in ("rejected", "withdrawn") and one.drafter_id == user_id
    ]
    form = await next_form(session, edoc) if linked else None
    return HandoffView(
        row=row,
        can_next=linked and mine and not busy,
        draft_id=drafts[-1] if drafts else None,
        revise_id=closed[-1] if closed else None,
        next_form=form.name if form else "",
        status=EDOC_HANDOFF_STATUSES[row.status],
        department=department.name if department else "",
        receivers=[one.name for one in targets.values()],
        assignee=assignee.name if assignee else "",
        history=[one for one in rows[:-1] if one.comment],
        can_accept=waiting and receives,
        can_return=not busy
        and ((waiting and receives) or mine or (leads and not assignee.is_active)),
        can_finish=not linked and mine,
        can_transfer=not busy and (mine or leads or (waiting and user_id == head)),
        taken=processing and not mine and receives,
        can_resend=edoc.drafter_id == user_id
        and (row.status == "returned" or (stuck and not busy)),
    )


async def _require(
    session: AsyncSession, edoc: Edoc, handoff_id: int, user_id: int, right: str
) -> EdocHandoff:
    found = await view(session, edoc, user_id)
    # 거의 동시에 눌러 다른 사람이 먼저 접수한 경우. 문서 행을 잠그므로 한 명만 접수된다.
    if (
        found is not None
        and found.row.id == handoff_id
        and found.taken
        and right in ("can_accept", "can_return")
        and not getattr(found, right)
    ):
        raise EdocError(f"이미 {found.assignee} 님이 접수했습니다.", stale=True)
    if found is None or found.row.id != handoff_id or not getattr(found, right):
        raise EdocError(
            "이미 처리되었거나 할 수 없는 동작입니다. 화면을 새로 고쳐 주세요.", stale=True
        )
    return found.row


def _comment(value: str, required: str = "") -> str | None:
    value = value.strip()
    if required and not value:
        raise EdocError(required)
    if len(value) > COMMENT_LENGTH:
        raise EdocError(f"{COMMENT_LENGTH:,}자까지 쓸 수 있습니다.")
    return value or None


async def accept(session: AsyncSession, edoc: Edoc, handoff_id: int, user_id: int) -> None:
    row = await _require(session, edoc, handoff_id, user_id, "can_accept")
    row.status = "processing"
    row.assignee_id = user_id
    row.accepted_at = datetime.now(UTC)
    _audit(session, row, user_id, "accept")
    await announce(session, edoc.post_id)


async def send_back(
    session: AsyncSession, edoc: Edoc, handoff_id: int, user_id: int, comment: str
) -> None:
    row = await _require(session, edoc, handoff_id, user_id, "can_return")
    row.comment = _comment(comment, "반송 사유를 적어 주세요.")
    row.status = "returned"
    row.closed_at = datetime.now(UTC)
    row.closed_by = user_id
    _audit(session, row, user_id, "return")
    await notify.enqueue(session, "edoc_returned", edoc.post_id, [edoc.drafter_id], user_id)
    await announce(session, edoc.post_id)


async def finish(
    session: AsyncSession, edoc: Edoc, handoff_id: int, user_id: int, comment: str
) -> None:
    row = await _require(session, edoc, handoff_id, user_id, "can_finish")
    row.comment = _comment(comment)
    row.status = "done"
    row.closed_at = datetime.now(UTC)
    row.closed_by = user_id
    if edoc.drafter_id == user_id:
        row.seen_at = row.closed_at
    _audit(session, row, user_id, "finish")
    await notify.enqueue(session, "edoc_done", edoc.post_id, [edoc.drafter_id], user_id)
    await announce(session, edoc.post_id)


async def transfer(
    session: AsyncSession, edoc: Edoc, handoff_id: int, user_id: int, new_id: int | None
) -> None:
    """같은 부서의 팀원에게 넘긴다. 앞서 맡은 사람도 문서를 계속 본다."""
    row = await _require(session, edoc, handoff_id, user_id, "can_transfer")
    if new_id not in await team_ids(session, row.department_id) or new_id == row.assignee_id:
        raise EdocError("접수 부서의 다른 팀원을 골라 주세요.")
    old_id = row.assignee_id
    known = set(await _targets(session, row))
    session.add_all(
        EdocHandoffTarget(handoff_id=row.id, user_id=one)
        for one in {new_id, old_id} - known - {None}
    )
    row.assignee_id = new_id
    row.status = "processing"
    row.accepted_at = row.accepted_at or datetime.now(UTC)
    _audit(session, row, user_id, "transfer", old_user_id=old_id, user_id=new_id)
    await session.flush()
    await notify.enqueue(session, "edoc_receive", edoc.post_id, [new_id], user_id)
    await announce(session, edoc.post_id)


async def resend(
    session: AsyncSession,
    edoc: Edoc,
    setting: Mapping,
    handoff_id: int,
    user_id: int,
    plan: Mapping,
) -> None:
    row = await _require(session, edoc, handoff_id, user_id, "can_resend")
    await check_plan(session, setting, plan)
    if row.status != "returned":
        row.status = "returned"
        row.closed_at = datetime.now(UTC)
    edoc.plan = {**edoc.plan, "handoff": dict(plan)}
    await session.flush()
    await start(session, edoc, setting, user_id)


async def end(session: AsyncSession, edoc: Edoc, handoff_id: int, user_id: int) -> None:
    row = await _require(session, edoc, handoff_id, user_id, "can_resend")
    row.status = "ended"
    row.closed_at = datetime.now(UTC)
    row.closed_by = user_id
    _audit(session, row, user_id, "end")
    await announce(session, edoc.post_id)


async def mark_seen(session: AsyncSession, edoc: Edoc) -> bool:
    """기안자가 처리 완료를 봤다."""
    result = await session.execute(
        update(EdocHandoff)
        .where(
            EdocHandoff.post_id == edoc.post_id,
            EdocHandoff.status == "done",
            EdocHandoff.seen_at.is_(None),
        )
        .values(seen_at=datetime.now(UTC))
    )
    return result.rowcount > 0
