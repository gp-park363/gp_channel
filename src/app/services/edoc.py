"""전자결재 문서(edoc_channel.md 5절). 기안, 결재선, 결재·합의·반려·회수, 결재함.

볼 수 있는 사람은 permissions.py가 판정한다.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import and_, delete, exists, func, not_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.markdown import render_markdown
from app.core.templating import LOCAL_TZ
from app.models import (
    EDOC_HANDOFF_STATUSES,
    EDOC_STATUSES,
    Attachment,
    Department,
    Edoc,
    EdocCounter,
    EdocForm,
    EdocFormVersion,
    EdocHandoff,
    EdocHandoffTarget,
    EdocPastStep,
    EdocReference,
    EdocRound,
    EdocStep,
    Post,
    ThreadRead,
    User,
)
from app.services import edoc_handoff, notify
from app.services.approvals import people_rows
from app.services.audit import record_audit
from app.services.edoc_forms import allowed_departments, published_version
from app.services.edoc_rules import (
    MAX_PEOPLE,
    EdocError,
    LineStep,
    arrange,
    cell_text,
    subtotals,
    totals,
)
from app.services.org import HeadFinder, team_ids
from app.services.thread_reads import baseline, new_reply_counts

PAGE_SIZE = 50
COMMENT_LENGTH = 1000
# 왼쪽 메뉴와 그 안에서 고르는 필터(edoc_channel.md 10절). 한 문서는 한 메뉴에만 나온다.
MENUS = {"todo": "처리할 것", "doing": "진행 중", "closed": "완료"}
ALL = "all"
KINDS = {
    "todo": {
        ALL: "전체",
        "turn": "결재",
        "receive": "접수대기",
        "process": "접수 처리",
        "returned": "반송",
        "draft": "임시저장",
    },
    "doing": {
        ALL: "전체",
        "mine": "내가 올림",
        "done": "내가 결재",
        "received": "접수됨",
        "reference": "참조",
    },
    "closed": {
        ALL: "전체",
        "mine": "내가 올림",
        "done": "내가 처리",
        "received": "접수됨",
        "reference": "참조",
    },
}


def audit(session: AsyncSession, edoc: Edoc, actor_id: int, action: str, **detail: object) -> None:
    """감사 로그는 시스템 관리자가 본다. 제목, 본문, 의견은 싣지 않는다."""
    record_audit(
        session,
        actor_id=actor_id,
        action=f"edoc.{action}",
        target_type="edoc",
        target_id=edoc.post_id,
        **detail,
    )


async def lock_edoc(session: AsyncSession, post_id: int) -> Edoc:
    edoc = await session.get(Edoc, post_id, with_for_update=True, populate_existing=True)
    if edoc is None:
        raise EdocError("문서를 찾을 수 없습니다.")
    return edoc


async def reference_ids(session: AsyncSession, post_id: int) -> list[int]:
    return list(
        await session.scalars(
            select(EdocReference.user_id)
            .join(User, User.id == EdocReference.user_id)
            .where(EdocReference.post_id == post_id)
            .order_by(User.name, User.id)
        )
    )


async def steps_of(session: AsyncSession, post_id: int) -> list[EdocStep]:
    return list(
        await session.scalars(
            select(EdocStep)
            .where(EdocStep.post_id == post_id)
            .order_by(EdocStep.step_no, EdocStep.id)
            .execution_options(populate_existing=True)
        )
    )


# 결재선 ----------------------------------------------------------------------------------------


@dataclass
class Resolved:
    """사람으로 푼 결재 단계 하나. 기안 화면과 상신이 함께 쓴다."""

    kind: str
    label: str
    # fixed(양식이 정함), pick(양식이 기안자에게 맡김), extra(기안자가 더함)
    mode: str
    key: str = ""
    people: list[int] = field(default_factory=list)
    note: str = ""
    error: str = ""
    optional: bool = False


async def resolve_line(
    session: AsyncSession,
    definition: Mapping,
    line: Sequence[Mapping],
    drafter_id: int,
    department_id: int | None,
) -> list[Resolved]:
    finder = await HeadFinder.load(session)
    steps = {step["key"]: step for step in definition["steps"]}
    wanted = {one for item in line for one in item["people"]}
    wanted |= {one for step in steps.values() for one in step.get("people", [])}
    active = set(
        await session.scalars(select(User.id).where(User.id.in_(wanted), User.status == "active"))
    )
    team = await team_ids(session, department_id) if department_id else set()

    def head(row: Resolved, start: int | None) -> None:
        found, skipped = finder.find(start, drafter_id)
        if found is not None:
            row.people = [found]
        elif skipped:
            row.note = "기안자가 부서장이고 위에 부서장이 없어 생략합니다."
        else:
            where = finder.names.get(start, "")
            row.error = f"{where}의 부서장이 정해지지 않았습니다. 관리자에게 지정을 요청해 주세요."

    rows = []
    for item in line:
        step = steps.get(item.get("key"))
        if step is None:
            row = Resolved(item["kind"], "추가", "extra", people=list(item["people"]))
            scope = None
        else:
            mode = "pick" if step["assign"] == "pick" else "fixed"
            row = Resolved(step["kind"], step["label"], mode, step["key"])
            row.optional = bool(step.get("optional"))
            scope = None
            if step["assign"] == "drafter_head":
                if department_id is None:
                    row.error = "소속이 없어 부서장을 찾을 수 없습니다."
                else:
                    head(row, department_id)
            elif step["assign"] == "upper_head":
                upper = finder.parents.get(department_id)
                if department_id is None:
                    row.error = "소속이 없어 부서장을 찾을 수 없습니다."
                elif upper is None:
                    row.note = "상위 소속이 없어 생략합니다."
                else:
                    head(row, upper)
            elif step["assign"] == "dept_head":
                head(row, step["department_id"])
            elif step["assign"] == "user":
                row.people = [one for one in step["people"] if one != drafter_id]
                if not row.people:
                    row.note = "기안자 본인이라 생략합니다."
            else:
                row.people = list(item["people"])
                scope = {"department": team, "list": set(step["people"])}.get(step["scope"])
        if row.mode != "fixed":
            if not row.people and not row.optional:
                row.error = f"'{row.label}' 단계의 사람을 골라 주세요."
            elif drafter_id in row.people:
                row.error = "기안자 본인은 결재선에 넣을 수 없습니다."
            elif scope is not None and set(row.people) - scope:
                row.error = f"'{row.label}' 단계에서 고를 수 없는 사람이 있습니다."
        if not row.error and set(row.people) & wanted - active:
            row.error = f"'{row.label}' 단계에 비활성인 사용자가 있습니다."
        rows.append(row)
    return rows


async def planner_steps(session: AsyncSession, rows: Sequence[Resolved]) -> list[dict]:
    """기안 화면의 결재선 편집기에 넘길 값."""
    people = {
        one["id"]: one
        for one in await people_rows(session, list({one for row in rows for one in row.people}))
    }
    return [
        {
            "key": row.key,
            "kind": row.kind,
            "label": row.label,
            "mode": row.mode,
            "optional": row.optional,
            "note": row.note,
            # 고르지 않은 칸의 안내는 편집기가 따로 보여 준다.
            "error": row.error if row.mode == "fixed" else "",
            "people": [people[one] for one in row.people if one in people],
        }
        for row in rows
    ]


# 값 보여 주기 ----------------------------------------------------------------------------------


@dataclass
class ValueView:
    label: str
    kind: str
    text: str = ""
    html: str = ""
    files: list[Attachment] = field(default_factory=list)
    columns: list[dict] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    totals: list[str] = field(default_factory=list)
    # 표의 부분합 [(첫 열 값, 행들, 칸별 합계)]. 비면 행을 입력한 순서대로 보인다.
    groups: list[tuple[str, list[list[str]], list[str]]] = field(default_factory=list)
    # 체크와 여러 개 선택은 고르지 않은 선택지까지 [(이름, 골랐는지)]로 보인다.
    options: list[tuple[str, bool]] = field(default_factory=list)
    empty: bool = False


async def value_views(
    session: AsyncSession,
    post_id: int,
    fields: Sequence[Mapping],
    values: Mapping,
    round_no: int | None = None,
) -> list[ValueView]:
    """기안 화면과 같은 모양으로 보이도록 비운 항목까지 양식의 순서대로 돌려준다."""
    users, departments = set(), set()
    for spec in fields:
        value = values.get(spec["key"])
        if value and spec["kind"] == "person":
            users |= set(value)
        elif value and spec["kind"] == "department":
            departments.add(value)
    names = dict(
        (await session.execute(select(User.id, User.name).where(User.id.in_(users)))).all()
    )
    places = dict(
        (
            await session.execute(
                select(Department.id, Department.name).where(Department.id.in_(departments))
            )
        ).all()
    )
    files = {row.id: row for row in await attachments(session, post_id, round_no)}
    views = []
    for spec in fields:
        value = values.get(spec["key"])
        view = ValueView(spec["label"], spec["kind"], empty=value in (None, "", [], False))
        if spec["kind"] == "multiselect":
            view.options = [(one, one in (value or [])) for one in spec["options"]]
        elif spec["kind"] == "check":
            view.options = [("예" if value else "아니오", bool(value))]
        elif spec["kind"] == "table":
            view.columns = spec["columns"]
        views.append(view)
        if view.empty:
            continue
        if spec["kind"] == "person":
            view.text = ", ".join(names.get(one, "") for one in value)
        elif spec["kind"] == "department":
            view.text = places.get(value, "")
        elif spec["kind"] == "file":
            view.files = [files[one] for one in value if one in files]
        elif spec["kind"] == "markdown":
            view.text, view.html = value, render_markdown(value)
        elif spec["kind"] == "table":
            view.rows = [
                [cell_text(column, row.get(column["key"])) for column in spec["columns"]]
                for row in value
            ]
            found = totals(spec, value)
            if found:
                view.totals = [found.get(column["key"], "") for column in spec["columns"]]
            view.groups = [
                (
                    name,
                    [view.rows[at] for at in rows],
                    [sums.get(column["key"], "") for column in spec["columns"]],
                )
                for name, rows, sums in subtotals(spec, value)
            ]
        else:
            view.text = cell_text(spec, value)
    return views


def body_text(views: Sequence[ValueView]) -> str:
    """검색에 쓰려고 글의 본문에 담는 사본."""
    lines = []
    for view in views:
        if view.empty:
            continue
        if view.kind == "file":
            text = ", ".join(file.file_name for file in view.files)
        elif view.kind == "table":
            text = "\n".join(" / ".join(cell for cell in row if cell) for row in view.rows)
        else:
            text = view.text
        lines.append(f"{view.label}: {text}")
    return "\n".join(lines)


async def attachments(
    session: AsyncSession, post_id: int, round_no: int | None = None
) -> list[Attachment]:
    """지금 차수의 첨부. round_no를 주면 지난 차수의 것이다."""
    shown = Attachment.removed_version.is_(None)
    if round_no is not None:
        shown = and_(
            Attachment.added_version <= round_no,
            or_(shown, Attachment.removed_version > round_no),
        )
    return list(
        await session.scalars(
            select(Attachment)
            .where(Attachment.post_id == post_id, Attachment.deleted_at.is_(None), shown)
            .order_by(Attachment.id)
        )
    )


def field_files(fields: Sequence[Mapping], values: Mapping) -> set[int]:
    """파일 항목에 낸 첨부 번호. 나머지 첨부는 문서의 일반 첨부다."""
    return {
        one for spec in fields if spec["kind"] == "file" for one in values.get(spec["key"]) or []
    }


# 진행 ------------------------------------------------------------------------------------------


def retain_until(closed_at: datetime, years: int) -> datetime:
    day = 28 if (closed_at.month, closed_at.day) == (2, 29) else closed_at.day
    return closed_at.replace(year=closed_at.year + years, day=day)


async def next_number(session: AsyncSession, code: str, now: datetime) -> str:
    year = now.astimezone(LOCAL_TZ).year
    statement = insert(EdocCounter).values(code=code, year=year, last_no=1)
    number = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=[EdocCounter.code, EdocCounter.year],
            set_={"last_no": EdocCounter.last_no + 1},
        ).returning(EdocCounter.last_no)
    )
    return f"{code}-{year}-{number:04d}"


async def current_version(session: AsyncSession, edoc: Edoc) -> EdocFormVersion:
    """임시저장이 쓰는 판이 지금 발행된 판인지 확인한다."""
    version = await session.get(EdocFormVersion, edoc.version_id)
    form = await session.get(EdocForm, version.form_id)
    if not form.active:
        raise EdocError("사용을 중지한 양식입니다. 다른 양식으로 기안해 주세요.")
    latest = await published_version(session, form.id)
    if latest.id != version.id:
        raise EdocError("양식이 새로 발행되었습니다. 화면을 새로 고쳐 주세요.", stale=True)
    return version


async def _close(session: AsyncSession, edoc: Edoc, status: str, now: datetime) -> None:
    version = await session.get(EdocFormVersion, edoc.version_id)
    edoc.status = status
    edoc.closed_at = now
    edoc.retain_until = retain_until(now, version.definition["retention_years"])


async def _send(session: AsyncSession, edoc: Edoc, actor_id: int) -> None:
    """승인된 문서를 양식이 정한 대로 다른 부서에 보내고, 앞 문서가 있으면 그 전달을 끝낸다."""
    await session.flush()
    await edoc_handoff.complete_previous(session, edoc, actor_id)
    version = await session.get(EdocFormVersion, edoc.version_id)
    if handoff := version.definition.get("handoff"):
        await edoc_handoff.start(session, edoc, handoff, actor_id)


async def submit(session: AsyncSession, edoc: Edoc, post: Post, drafter: User) -> None:
    """결재선을 사람으로 풀어 복사하고 첫 단계를 시작한다."""
    if edoc.status != "draft":
        raise EdocError("이미 상신한 문서입니다.", stale=True)
    await edoc_handoff.check_continue(session, edoc)
    definition = (await current_version(session, edoc)).definition
    allowed = [row.id for row in await allowed_departments(session, definition, drafter.id)]
    if edoc.department_id not in allowed and (allowed or definition["departments"]):
        raise EdocError("기안할 수 없는 부서입니다. 기안 부서를 다시 골라 주세요.")
    rows = await resolve_line(
        session, definition, edoc.plan.get("line", []), drafter.id, edoc.department_id
    )
    for row in rows:
        if row.error:
            raise EdocError(row.error)
    line = arrange([LineStep(row.kind, row.people) for row in rows])
    if not definition["self_complete"] and not any(step.kind == "approve" for step in line):
        raise EdocError("결재할 사람이 없습니다. 결재선을 확인해 주세요.")

    if handoff := definition.get("handoff"):
        await edoc_handoff.check_plan(session, handoff, edoc.plan.get("handoff") or {})
    people = {one for step in line for one in step.people} | {drafter.id}
    references = {*definition["references"], *edoc.plan.get("references", [])} - people
    active = set(
        await session.scalars(
            select(User.id).where(User.id.in_(references), User.status == "active")
        )
    )
    if set(edoc.plan.get("references", [])) & references - active:
        raise EdocError("참조자에 비활성인 사용자가 있습니다.")
    references = active
    if len(references) > 2 * MAX_PEOPLE:
        raise EdocError("참조자가 너무 많습니다.")

    now = datetime.now(UTC)
    session.add_all(
        EdocStep(post_id=edoc.post_id, step_no=number, kind=step.kind, user_id=one)
        for number, step in enumerate(line, start=1)
        for one in step.people
    )
    session.add_all(EdocReference(post_id=edoc.post_id, user_id=one) for one in references)
    # 다시 상신하는 문서는 번호를 그대로 쓴다.
    if edoc.number is None:
        edoc.number = await next_number(session, definition["code"], now)
    edoc.visibility = definition["visibility"]
    edoc.submitted_at = now
    post.is_draft = False
    if line:
        edoc.status = "in_progress"
        edoc.current_step = 1
    else:
        # 기안자 본인 완료. 결과를 따로 알릴 것이 없다.
        await _close(session, edoc, "approved", now)
        edoc.result_seen_at = now
    await session.flush()
    audit(
        session,
        edoc,
        drafter.id,
        "submit",
        approvers=[one for s in line for one in s.people],
        round=edoc.round,
    )
    if line:
        await notify.enqueue(session, "edoc_turn", edoc.post_id, line[0].people, drafter.id)
    await notify.enqueue(session, "edoc_reference", edoc.post_id, references, drafter.id)
    if not line:
        await _send(session, edoc, drafter.id)
    await edoc_handoff.announce(session, edoc.post_id)


REVISABLE = ("rejected", "withdrawn")


async def can_revise(session: AsyncSession, edoc: Edoc) -> bool:
    """반려·회수되어 고쳐서 다시 상신할 수 있는가. 앞 문서를 다른 문서가 이어 갔으면 안 된다."""
    return edoc.status in REVISABLE and (
        edoc.previous_post_id is None
        or await edoc_handoff.may_continue(session, edoc.previous_post_id, edoc.drafter_id)
    )


async def revision_draft(session: AsyncSession, post_id: int) -> Edoc | None:
    """이 문서를 고치고 있는 임시저장."""
    return await session.scalar(
        select(Edoc)
        .join(Post, Post.id == Edoc.post_id)
        .where(Edoc.revision_of == post_id, Edoc.status == "draft", Post.deleted_at.is_(None))
        .order_by(Edoc.post_id.desc())
        .limit(1)
    )


async def resubmit(session: AsyncSession, draft: Edoc, draft_post: Post, drafter: User) -> Edoc:
    """고친 임시저장을 원래 문서에 합쳐 다음 차수로 상신한다. 지난 차수는 이력으로 옮긴다."""
    edoc = await lock_edoc(session, draft.revision_of)
    post = await session.get(Post, edoc.post_id, populate_existing=True)
    if post.deleted_at is not None or edoc.status not in REVISABLE:
        raise EdocError("이미 다시 상신했거나 고칠 수 없는 문서입니다.", stale=True)
    now = datetime.now(UTC)
    session.add(
        EdocRound(
            post_id=edoc.post_id,
            round=edoc.round,
            version_id=edoc.version_id,
            department_id=edoc.department_id,
            title=post.title,
            values=edoc.values,
            status=edoc.status,
            submitted_at=edoc.submitted_at,
            closed_at=edoc.closed_at,
        )
    )
    await session.flush()
    for step in await steps_of(session, edoc.post_id):
        session.add(
            EdocPastStep(
                post_id=step.post_id,
                round=edoc.round,
                step_no=step.step_no,
                kind=step.kind,
                user_id=step.user_id,
                status=step.status,
                comment=step.comment,
                acted_at=step.acted_at,
            )
        )
        await session.delete(step)
    await session.execute(delete(EdocReference).where(EdocReference.post_id == edoc.post_id))
    following = edoc.round + 1
    await session.execute(
        update(Attachment)
        .where(Attachment.post_id == edoc.post_id, Attachment.removed_version.is_(None))
        .values(removed_version=following)
    )
    await session.execute(
        update(Attachment)
        .where(Attachment.post_id == draft.post_id, Attachment.deleted_at.is_(None))
        .values(post_id=edoc.post_id, added_version=following)
    )
    edoc.round = following
    edoc.version_id = draft.version_id
    edoc.department_id = draft.department_id
    edoc.values = dict(draft.values)
    edoc.plan = dict(draft.plan)
    edoc.status = "draft"
    edoc.current_step = 0
    edoc.closed_at = edoc.retain_until = edoc.result_seen_at = None
    post.title, post.body_md = draft_post.title, draft_post.body_md
    draft_post.deleted_at = now
    draft_post.deleted_by = drafter.id
    await session.flush()
    await submit(session, edoc, post, drafter)
    return edoc


@dataclass
class RoundView:
    """지난 차수 하나."""

    row: EdocRound
    steps: list[EdocPastStep]
    views: list[ValueView]
    attachments: list[Attachment]


async def past_rounds(session: AsyncSession, edoc: Edoc) -> list[RoundView]:
    """지난 차수들. 최근 것부터."""
    if edoc.round == 1:
        return []
    steps: dict[int, list[EdocPastStep]] = {}
    for step in await session.scalars(
        select(EdocPastStep)
        .where(EdocPastStep.post_id == edoc.post_id)
        .order_by(EdocPastStep.step_no, EdocPastStep.id)
    ):
        steps.setdefault(step.round, []).append(step)
    found = []
    for row in await session.scalars(
        select(EdocRound).where(EdocRound.post_id == edoc.post_id).order_by(EdocRound.round.desc())
    ):
        version = await session.get(EdocFormVersion, row.version_id)
        fields = version.definition["fields"]
        used = field_files(fields, row.values)
        files = await attachments(session, edoc.post_id, row.round)
        found.append(
            RoundView(
                row,
                steps.get(row.round, []),
                await value_views(session, edoc.post_id, fields, row.values, row.round),
                [one for one in files if one.id not in used],
            )
        )
    return found


def my_turn(edoc: Edoc, steps: Iterable[EdocStep], user_id: int) -> EdocStep | None:
    if edoc.status != "in_progress":
        return None
    return next(
        (
            step
            for step in steps
            if step.step_no == edoc.current_step
            and step.user_id == user_id
            and step.status == "waiting"
        ),
        None,
    )


def can_withdraw(edoc: Edoc, steps: Iterable[EdocStep], user_id: int) -> bool:
    """아무도 승인·동의하지 않았을 때만 기안자가 회수한다."""
    return (
        edoc.status == "in_progress"
        and edoc.drafter_id == user_id
        and all(step.status == "waiting" for step in steps)
    )


async def act(
    session: AsyncSession, edoc: Edoc, user_id: int, action: str, step_no: int, comment: str
) -> None:
    """승인·동의 또는 반려. edoc은 잠근 행이다."""
    steps = await steps_of(session, edoc.post_id)
    mine = my_turn(edoc, steps, user_id)
    if mine is None or edoc.current_step != step_no:
        raise EdocError(
            "이미 처리되었거나 내 차례가 아닙니다. 화면을 새로 고쳐 주세요.", stale=True
        )
    comment = comment.strip()
    if len(comment) > COMMENT_LENGTH:
        raise EdocError(f"의견은 {COMMENT_LENGTH:,}자까지입니다.")
    now = datetime.now(UTC)
    mine.comment = comment or None
    mine.acted_at = now
    if action == "reject":
        if not comment:
            raise EdocError("반려 사유를 적어 주세요.")
        mine.status = "rejected"
        await _close(session, edoc, "rejected", now)
        audit(session, edoc, user_id, "reject", step_no=step_no)
        await notify.enqueue(session, "edoc_result", edoc.post_id, [edoc.drafter_id], user_id)
    else:
        mine.status = "approved"
        audit(session, edoc, user_id, mine.kind, step_no=step_no)
        waiting = [s for s in steps if s.step_no == step_no and s.status == "waiting"]
        if not waiting:
            later = [step for step in steps if step.step_no > step_no]
            if later:
                edoc.current_step = min(step.step_no for step in later)
                people = [s.user_id for s in later if s.step_no == edoc.current_step]
                await notify.enqueue(session, "edoc_turn", edoc.post_id, people, user_id)
            else:
                await _close(session, edoc, "approved", now)
                await _send(session, edoc, user_id)
                await notify.enqueue(
                    session, "edoc_result", edoc.post_id, [edoc.drafter_id], user_id
                )
    await session.flush()
    await edoc_handoff.announce(session, edoc.post_id)


async def withdraw(session: AsyncSession, edoc: Edoc, user_id: int) -> None:
    steps = await steps_of(session, edoc.post_id)
    if not can_withdraw(edoc, steps, user_id):
        raise EdocError("이미 승인이 시작되어 회수할 수 없습니다.", stale=True)
    await _close(session, edoc, "withdrawn", datetime.now(UTC))
    audit(session, edoc, user_id, "withdraw")
    await session.flush()
    await edoc_handoff.announce(session, edoc.post_id)


async def mark_seen(session: AsyncSession, edoc: Edoc, user_id: int) -> bool:
    """문서를 열면 참조와 결과를 본 것으로 한다. 바뀌면 True."""
    now = datetime.now(UTC)
    changed = False
    if edoc.status != "draft":
        result = await session.execute(
            update(EdocReference)
            .where(
                EdocReference.post_id == edoc.post_id,
                EdocReference.user_id == user_id,
                EdocReference.read_at.is_(None),
            )
            .values(read_at=now)
        )
        changed = result.rowcount > 0
    if (
        edoc.drafter_id == user_id
        and edoc.status in ("approved", "rejected")
        and edoc.result_seen_at is None
    ):
        edoc.result_seen_at = now
        changed = True
    if edoc.drafter_id == user_id and edoc.status == "approved":
        changed = await edoc_handoff.mark_seen(session, edoc) or changed
    return changed


# 결재함 ----------------------------------------------------------------------------------------


@dataclass
class EdocRow:
    post_id: int
    title: str
    number: str
    form_name: str
    status: str
    status_label: str
    drafter_name: str
    department: str
    at: datetime
    # 지금 차례인 사람
    waiting: list[str] = field(default_factory=list)
    # 승인 뒤 전달의 상태
    handoff: str = ""
    # 접수해 맡은 사람
    assignee: str = ""
    # 몇 번째 상신인가
    round: int = 1
    # 반려·회수된 문서를 고치고 있는 임시저장
    revising: bool = False
    replies: int = 0
    # 내가 대화를 마지막으로 본 뒤 남이 단 답글
    new_replies: int = 0
    # 처리할 것에서 내가 할 일의 종류
    todo: str = ""
    # 안 본 결과나 참조, 새 답글이 있다
    is_new: bool = False


def _handoff(*conditions):
    return exists().where(EdocHandoff.post_id == Edoc.post_id, *conditions)


def _latest_handoff(status: str, *conditions):
    """마지막으로 보낸 전달이 이 상태인가."""
    newer = aliased(EdocHandoff)
    return _handoff(
        EdocHandoff.status == status,
        ~exists().where(newer.post_id == EdocHandoff.post_id, newer.id > EdocHandoff.id),
        *conditions,
    )


def _targeted(user_id: int):
    """나에게 온 전달."""
    return exists().where(
        EdocHandoffTarget.handoff_id == EdocHandoff.id, EdocHandoffTarget.user_id == user_id
    )


def _processing(user_id: int):
    """접수해서 내가 처리할 차례."""
    following = aliased(Edoc)
    return _handoff(
        EdocHandoff.status == "processing",
        EdocHandoff.assignee_id == user_id,
        # 다음 문서가 결재 중이면 기다리는 것 말고 할 일이 없다.
        ~exists().where(
            following.previous_post_id == EdocHandoff.post_id,
            following.status == "in_progress",
        ),
    )


def _receiving(user_id: int):
    """내가 접수하거나 처리할 차례."""
    return or_(_handoff(EdocHandoff.status == "waiting", _targeted(user_id)), _processing(user_id))


def _turn(user_id: int):
    return exists().where(
        EdocStep.post_id == Edoc.post_id,
        EdocStep.step_no == Edoc.current_step,
        EdocStep.user_id == user_id,
        EdocStep.status == "waiting",
    )


def _box(box: str, user_id: int, headed: Sequence[int] = ()) -> list:
    if box == "turn":
        return [Edoc.status == "in_progress", _turn(user_id)]
    if box == "to_receive":
        return [_receiving(user_id)]
    if box == "receive":
        # 누군가 접수하면 빠진다. 부서장은 자기가 접수자가 아니어도 본다.
        return [
            _handoff(
                EdocHandoff.status == "waiting",
                or_(_targeted(user_id), EdocHandoff.department_id.in_(headed)),
            )
        ]
    if box == "received":
        # 내가 맡은 것과, 함께 받았거나 내 부서에 온 것 가운데 동료가 맡은 것.
        return [
            _handoff(
                EdocHandoff.accepted_at.is_not(None),
                or_(
                    EdocHandoff.assignee_id == user_id,
                    _targeted(user_id),
                    EdocHandoff.department_id.in_(headed),
                ),
            )
        ]
    if box == "accepted":
        return [_handoff(EdocHandoff.accepted_at.is_not(None), EdocHandoff.assignee_id == user_id)]
    if box == "returned":
        return [Edoc.drafter_id == user_id, _latest_handoff("returned")]
    if box == "handled":
        return [
            Edoc.drafter_id == user_id,
            _latest_handoff("done", EdocHandoff.seen_at.is_(None)),
        ]
    if box == "mine":
        return [Edoc.status != "draft", Edoc.drafter_id == user_id]
    if box == "done":
        return [
            or_(
                exists().where(
                    EdocStep.post_id == Edoc.post_id,
                    EdocStep.user_id == user_id,
                    EdocStep.status != "waiting",
                ),
                exists().where(
                    EdocPastStep.post_id == Edoc.post_id,
                    EdocPastStep.user_id == user_id,
                    EdocPastStep.status != "waiting",
                ),
                _handoff(
                    EdocHandoff.status.in_(("done", "returned")),
                    or_(EdocHandoff.assignee_id == user_id, EdocHandoff.closed_by == user_id),
                    EdocHandoff.closed_by.is_not(None),
                ),
            )
        ]
    if box in ("reference", "unread_reference"):
        conditions = [EdocReference.post_id == Edoc.post_id, EdocReference.user_id == user_id]
        if box == "unread_reference":
            conditions.append(EdocReference.read_at.is_(None))
        return [Edoc.status != "draft", exists().where(*conditions)]
    if box == "result":
        return [
            Edoc.status.in_(("approved", "rejected")),
            Edoc.drafter_id == user_id,
            Edoc.result_seen_at.is_(None),
        ]
    return [Edoc.status == "draft", Edoc.drafter_id == user_id]


async def _headed(session: AsyncSession, user_id: int) -> list[int]:
    """내가 부서장인 부서."""
    finder = await HeadFinder.load(session)
    return [one for one in finder.parents if finder.find(one, 0)[0] == user_id]


def _todo(kind: str, user_id: int, headed: Sequence[int]):
    if kind == "process":
        return _processing(user_id)
    return and_(*_box(kind, user_id, headed))


def _closed():
    """끝난 문서. 승인되어도 받은 부서의 처리가 남았으면 아직 진행 중이다."""
    return or_(
        Edoc.status.in_(("rejected", "withdrawn")),
        and_(
            Edoc.status == "approved",
            ~or_(*(_latest_handoff(one) for one in ("waiting", "processing", "returned"))),
        ),
    )


def _combine(menu: str, kind: str, todo: Mapping, other: Mapping, closed):
    """메뉴와 필터의 조건. todo와 other는 종류마다의 조건이다."""
    # 임시저장은 처리할 것의 필터로만 고르고 전체에는 넣지 않는다.
    any_todo = or_(*(rule for one, rule in todo.items() if one != "draft"))
    if menu == "todo":
        return any_todo if kind == ALL else todo[kind]
    return and_(
        or_(*other.values()) if kind == ALL else other[kind],
        closed if menu == "closed" else not_(closed),
        not_(any_todo),
    )


def _rules(user_id: int, headed: Sequence[int]) -> tuple[dict, dict]:
    return (
        {one: _todo(one, user_id, headed) for one in KINDS["todo"] if one != ALL},
        {one: and_(*_box(one, user_id, headed)) for one in KINDS["doing"] if one != ALL},
    )


def _in_menu(menu: str, kind: str, user_id: int, headed: Sequence[int]):
    return _combine(menu, kind, *_rules(user_id, headed), _closed())


async def menu_rows(
    session: AsyncSession, menu: str, kind: str, user_id: int, *, q: str = "", page: int = 1
) -> tuple[list[EdocRow], bool]:
    """메뉴의 문서. 처리할 것은 할 일의 종류를, 나머지는 아직 보지 않았는지를 함께 담는다."""
    headed = await _headed(session, user_id)
    rule = _in_menu(menu, kind, user_id, headed)
    rows, more = await box_rows(
        session, [rule], user_id, oldest=menu == "todo" and kind != "draft", q=q, page=page
    )
    ids = [row.post_id for row in rows]
    if menu == "todo":
        for one, label in KINDS["todo"].items():
            if one in (ALL, "draft"):
                continue
            mine = await _among(session, ids, _todo(one, user_id, headed))
            for row in rows:
                if row.post_id in mine:
                    row.todo = row.todo or label
    else:
        new = await _among(session, ids, _is_new(user_id, await baseline(session)))
        for row in rows:
            row.is_new = row.post_id in new
    return rows, more


async def _among(session: AsyncSession, ids: Sequence[int], rule) -> set[int]:
    return set(await session.scalars(select(Edoc.post_id).where(Edoc.post_id.in_(ids), rule)))


async def box_rows(
    session: AsyncSession,
    box: str | Sequence,
    user_id: int,
    *,
    oldest: bool = False,
    q: str = "",
    page: int = 1,
) -> tuple[list[EdocRow], bool]:
    """box는 묶음의 이름이거나 조건의 목록이다."""
    if isinstance(box, str):
        # 결재할 문서는 오래 기다린 것부터, 나머지는 새 것부터 보여 준다.
        oldest = box in ("turn", "to_receive")
        rules = _box(box, user_id)
    else:
        rules = box
    at = func.coalesce(Edoc.submitted_at, Post.edited_at, Post.created_at)
    query = (
        select(Edoc, Post.title, EdocForm.name, User.name, Department.name, at)
        .join(Post, Post.id == Edoc.post_id)
        .join(EdocFormVersion, EdocFormVersion.id == Edoc.version_id)
        .join(EdocForm, EdocForm.id == EdocFormVersion.form_id)
        .join(User, User.id == Edoc.drafter_id)
        .outerjoin(Department, Department.id == Edoc.department_id)
        .where(Post.deleted_at.is_(None), *rules)
    )
    if q.strip():
        query = query.where(
            or_(
                Post.title.icontains(q.strip(), autoescape=True),
                Post.body_md.icontains(q.strip(), autoescape=True),
                Edoc.number.icontains(q.strip(), autoescape=True),
            )
        )
    order = at.asc() if oldest else at.desc()
    rows = (
        await session.execute(
            query.order_by(order, Edoc.post_id)
            .offset((max(page, 1) - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE + 1)
        )
    ).all()
    shown = rows[:PAGE_SIZE]
    waiting: dict[int, list[str]] = {}
    for post_id, name in await session.execute(
        select(EdocStep.post_id, User.name)
        .join(Edoc, Edoc.post_id == EdocStep.post_id)
        .join(User, User.id == EdocStep.user_id)
        .where(
            EdocStep.post_id.in_([row[0].post_id for row in shown]),
            Edoc.status == "in_progress",
            EdocStep.step_no == Edoc.current_step,
            EdocStep.status == "waiting",
        )
        .order_by(EdocStep.id)
    ):
        waiting.setdefault(post_id, []).append(name)
    ids = [row[0].post_id for row in shown]
    replies = dict(
        (
            await session.execute(
                select(Post.parent_post_id, func.count())
                .where(Post.parent_post_id.in_(ids), Post.deleted_at.is_(None))
                .group_by(Post.parent_post_id)
            )
        ).all()
    )
    fresh = await new_reply_counts(session, ids, user_id)
    sent = {
        post_id: (state, name or "")
        for post_id, state, name in await session.execute(
            select(EdocHandoff.post_id, EdocHandoff.status, User.name)
            .outerjoin(User, User.id == EdocHandoff.assignee_id)
            .where(EdocHandoff.post_id.in_(ids))
            .order_by(EdocHandoff.id)
        )
    }
    return [
        EdocRow(
            post_id=edoc.post_id,
            title=title or "",
            number=edoc.number or "",
            form_name=form_name,
            status=edoc.status,
            status_label=EDOC_STATUSES[edoc.status],
            drafter_name=drafter,
            department=department or "",
            at=when,
            waiting=waiting.get(edoc.post_id, []),
            handoff=EDOC_HANDOFF_STATUSES.get(sent.get(edoc.post_id, ("", ""))[0], ""),
            assignee=sent.get(edoc.post_id, ("", ""))[1],
            round=edoc.round,
            revising=edoc.revision_of is not None,
            replies=replies.get(edoc.post_id, 0),
            new_replies=fresh.get(edoc.post_id, 0),
        )
        for edoc, title, form_name, drafter, department, when in shown
    ], len(rows) > PAGE_SIZE


# 내 할 일에 올라오는 묶음
WAITING_BOXES = ("turn", "to_receive", "returned", "handled", "result", "unread_reference")
# 새 답글을 알리는 묶음. 열람 범위가 넓어 읽기만 하는 문서의 답글은 알리지 않는다.
MY_BOXES = ("turn", "to_receive", "accepted", "mine", "done", "reference")


def _any_box(boxes: Iterable[str], user_id: int):
    return or_(*(and_(*_box(box, user_id)) for box in boxes))


def _has_new_reply(user_id: int, start: int):
    """내가 대화를 마지막으로 본 뒤 남이 단 답글이 있는가(thread_reads와 같은 기준)."""
    reply = aliased(Post)
    last_read = (
        select(ThreadRead.last_reply_id)
        .where(ThreadRead.user_id == user_id, ThreadRead.post_id == reply.parent_post_id)
        .correlate(reply)
        .scalar_subquery()
    )
    return exists().where(
        reply.parent_post_id == Edoc.post_id,
        reply.deleted_at.is_(None),
        reply.author_id != user_id,
        reply.id > func.coalesce(last_read, start),
    )


def _is_new(user_id: int, start: int):
    """안 본 결과나 참조, 새 답글이 있다. 동료가 맡은 문서의 답글은 알리지 않는다."""
    return or_(
        _any_box(("handled", "result", "unread_reference"), user_id),
        and_(_any_box(MY_BOXES, user_id), _has_new_reply(user_id, start)),
    )


async def _count(session: AsyncSession, condition) -> int:
    return (
        await session.scalar(
            select(func.count())
            .select_from(Edoc)
            .join(Post, Post.id == Edoc.post_id)
            .where(Post.deleted_at.is_(None), condition)
        )
    ) or 0


async def waiting_count(session: AsyncSession, user_id: int) -> int:
    """내 할 일에 더할 개수. 결재·접수할 문서, 반송, 안 본 결과와 참조다.

    한 문서가 여러 이유로 걸려도 한 번만 센다.
    """
    return await _count(session, _any_box(WAITING_BOXES, user_id))


async def badge_count(session: AsyncSession, user_id: int) -> int:
    """메뉴 배지. 할 일에 올라온 문서에 새 답글이 있는 문서를 더한다."""
    start = await baseline(session)
    unread = and_(_any_box(MY_BOXES, user_id), _has_new_reply(user_id, start))
    return await _count(session, or_(_any_box(WAITING_BOXES, user_id), unread))


@dataclass
class Mark:
    total: int
    # 처리할 것은 전체 개수, 나머지는 아직 보지 않은 것이 있는 문서의 개수
    new: int


async def menu_marks(session: AsyncSession, user_id: int) -> dict[str, dict[str, Mark]]:
    """메뉴와 필터에 붙일 개수."""
    start = await baseline(session)
    todo, other = _rules(user_id, await _headed(session, user_id))
    # 같은 조건을 여러 개수에 되풀이해 쓰면 느리므로, 문서마다 한 번만 따진 뒤 센다.
    flags = (
        select(
            *(rule.label(f"todo_{one}") for one, rule in todo.items()),
            *(rule.label(f"other_{one}") for one, rule in other.items()),
            _closed().label("closed"),
            _is_new(user_id, start).label("is_new"),
        )
        .join(Post, Post.id == Edoc.post_id)
        .where(Post.deleted_at.is_(None), or_(*todo.values(), *other.values()))
        .cte("flags")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    todo = {one: flags.c[f"todo_{one}"] for one in todo}
    other = {one: flags.c[f"other_{one}"] for one in other}
    keys, counts = [], []
    for menu, kinds in KINDS.items():
        for kind in kinds:
            rule = _combine(menu, kind, todo, other, flags.c.closed)
            new = rule if menu == "todo" else and_(rule, flags.c.is_new)
            keys.append((menu, kind))
            counts += [func.count().filter(rule), func.count().filter(new)]
    found = (await session.execute(select(*counts).select_from(flags))).one()
    marks: dict[str, dict[str, Mark]] = {}
    for at, (menu, kind) in enumerate(keys):
        marks.setdefault(menu, {})[kind] = Mark(found[at * 2], found[at * 2 + 1])
    return marks


# 멈춘 결재(결재 관리자) ------------------------------------------------------------------------


@dataclass
class Stalled:
    step_id: int
    post_id: int
    number: str
    title: str
    drafter_name: str
    kind: str
    step_no: int
    blocked_name: str


async def stalled(session: AsyncSession) -> list[Stalled]:
    """결재자가 비활성이라 끝날 수 없는 문서. 제목과 막힌 단계만 담는다."""
    blocked = select(User.id, User.name).where(User.status != "active").subquery()
    rows = await session.execute(
        select(EdocStep, Edoc.number, Post.title, User.name, blocked.c.name)
        .join(Edoc, Edoc.post_id == EdocStep.post_id)
        .join(Post, Post.id == Edoc.post_id)
        .join(User, User.id == Edoc.drafter_id)
        .join(blocked, blocked.c.id == EdocStep.user_id)
        .where(Edoc.status == "in_progress", EdocStep.status == "waiting")
        .order_by(Edoc.submitted_at, EdocStep.step_no)
    )
    return [
        Stalled(
            step.id, step.post_id, number or "", title or "", drafter, step.kind, step.step_no, name
        )
        for step, number, title, drafter, name in rows
    ]


async def replace_person(
    session: AsyncSession, step_id: int, new_id: int, actor_id: int, reason: str
) -> Edoc:
    """비활성이 된 결재자를 다른 사람으로 바꾼다."""
    step = await session.get(EdocStep, step_id)
    if step is None:
        raise EdocError("단계를 찾을 수 없습니다.")
    edoc = await lock_edoc(session, step.post_id)
    steps = await steps_of(session, edoc.post_id)
    old = await session.get(User, step.user_id)
    if edoc.status != "in_progress" or step.status != "waiting" or old.is_active:
        raise EdocError("바꿀 수 있는 단계가 아닙니다.", stale=True)
    if not reason.strip():
        raise EdocError("사유를 적어 주세요.")
    new = await session.get(User, new_id)
    if new is None or not new.is_active:
        raise EdocError("활성 사용자를 골라 주세요.")
    if new.id == actor_id:
        # 관리자는 참여자가 아니면 문서를 보지 못한다. 스스로 참여자가 되는 길을 막는다.
        raise EdocError("자신으로는 바꿀 수 없습니다.")
    if new.id == edoc.drafter_id or new.id in {one.user_id for one in steps}:
        raise EdocError("기안자나 이미 결재선에 있는 사람으로는 바꿀 수 없습니다.")
    step.user_id = new.id
    await session.flush()
    audit(
        session,
        edoc,
        actor_id,
        "replace",
        old_user_id=old.id,
        user_id=new.id,
        step_no=step.step_no,
        reason=reason.strip(),
    )
    if step.step_no == edoc.current_step:
        await notify.enqueue(session, "edoc_turn", edoc.post_id, [new.id], actor_id)
    await edoc_handoff.announce(session, edoc.post_id)
    return edoc
