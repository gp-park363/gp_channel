"""전자결재의 채널, 결재 관리자, 양식(edoc_channel.md 4절)."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Channel,
    Department,
    Edoc,
    EdocForm,
    EdocFormVersion,
    EdocManager,
    User,
    UserDepartment,
    WorkspaceGroup,
)
from app.services.admin import is_admin_email
from app.services.approvals import people_rows
from app.services.audit import record_audit
from app.services.edoc_handoff import default_receivers
from app.services.edoc_rules import (
    EdocError,
    check_publish,
    clean_code,
    clean_definition,
    empty_definition,
    samples,
)
from app.services.org import HeadFinder

EDOC_NAME = "결재"
# 결재 그룹과 채널을 처음 만들 때 두 요청이 겹치지 않게 잡는 잠금 번호(건의는 7_330_002)
CREATE_LOCK = 7_330_003


async def find_edoc_channel(session: AsyncSession) -> Channel | None:
    return await session.scalar(select(Channel).where(Channel.type == "edoc").limit(1))


async def edoc_channel(session: AsyncSession, user_id: int) -> Channel:
    """결재 채널은 하나다. 없으면 처음 기안하는 사람이 시스템 그룹과 함께 만든다."""
    channel = await find_edoc_channel(session)
    if channel is not None:
        return channel
    await session.execute(select(func.pg_advisory_xact_lock(CREATE_LOCK)))
    channel = await find_edoc_channel(session)
    if channel is not None:
        return channel
    group = WorkspaceGroup(name=EDOC_NAME, created_by=user_id, is_system=True)
    session.add(group)
    await session.flush()
    channel = Channel(group_id=group.id, type="edoc", name=EDOC_NAME, pin_limit=0)
    session.add(channel)
    await session.flush()
    return channel


# 결재 관리자 -----------------------------------------------------------------------------------


async def designated_managers(session: AsyncSession) -> list[dict[str, object]]:
    ids = list(
        await session.scalars(
            select(EdocManager.user_id)
            .join(User, User.id == EdocManager.user_id)
            .order_by(User.name, User.id)
        )
    )
    return await people_rows(session, ids)


async def add_managers(session: AsyncSession, user_ids: Iterable[int], actor_id: int) -> set[int]:
    """활성 사용자만 지정한다. 시스템 관리자는 이미 관리자라 넣지 않는다."""
    wanted = set(user_ids)
    users = list(
        await session.scalars(select(User).where(User.id.in_(wanted), User.status == "active"))
    )
    if len(users) != len(wanted):
        raise EdocError("지정할 수 없는 사람이 있습니다. 다시 골라 주세요.")
    rows = [
        {"user_id": user.id, "added_by": actor_id}
        for user in users
        if not is_admin_email(user.email)
    ]
    if not rows:
        return set()
    added = await session.scalars(
        insert(EdocManager).values(rows).on_conflict_do_nothing().returning(EdocManager.user_id)
    )
    return set(added)


async def remove_manager(session: AsyncSession, user_id: int) -> bool:
    result = await session.execute(delete(EdocManager).where(EdocManager.user_id == user_id))
    return result.rowcount > 0


# 양식 ------------------------------------------------------------------------------------------


@dataclass
class FormRow:
    form: EdocForm
    version: int | None
    has_draft: bool
    documents: int


async def form_rows(session: AsyncSession) -> list[FormRow]:
    counts = dict(
        (
            await session.execute(
                select(EdocFormVersion.form_id, func.count(Edoc.post_id))
                .join(Edoc, Edoc.version_id == EdocFormVersion.id)
                .where(Edoc.status != "draft")
                .group_by(EdocFormVersion.form_id)
            )
        ).all()
    )
    rows = await session.execute(
        select(
            EdocForm,
            func.max(EdocFormVersion.version),
            func.count().filter(EdocFormVersion.version.is_(None)),
        )
        .join(EdocFormVersion, EdocFormVersion.form_id == EdocForm.id)
        .group_by(EdocForm.id)
        .order_by(EdocForm.active.desc(), EdocForm.name, EdocForm.id)
    )
    return [
        FormRow(form, version, bool(drafts), counts.get(form.id, 0))
        for form, version, drafts in rows
    ]


async def draft_version(session: AsyncSession, form_id: int) -> EdocFormVersion | None:
    return await session.scalar(
        select(EdocFormVersion).where(
            EdocFormVersion.form_id == form_id, EdocFormVersion.version.is_(None)
        )
    )


async def published_version(session: AsyncSession, form_id: int) -> EdocFormVersion | None:
    return await session.scalar(
        select(EdocFormVersion)
        .where(EdocFormVersion.form_id == form_id, EdocFormVersion.version.is_not(None))
        .order_by(EdocFormVersion.version.desc())
        .limit(1)
    )


async def _check_code(session: AsyncSession, code: str, form_id: int | None) -> None:
    taken = await session.scalar(
        select(EdocForm.id).where(EdocForm.code == code, EdocForm.id != (form_id or 0))
    )
    if taken is not None:
        raise EdocError(f"문서번호 머리글 '{code}'은(는) 다른 양식이 쓰고 있습니다.")


async def create_form(session: AsyncSession, definition: Mapping) -> EdocForm:
    await _check_code(session, definition["code"], None)
    form = EdocForm(name=definition["name"], code=definition["code"])
    session.add(form)
    await session.flush()
    session.add(EdocFormVersion(form_id=form.id, definition=dict(definition)))
    await session.flush()
    return form


async def new_form(session: AsyncSession, name: str, code: str) -> EdocForm:
    name = " ".join(name.split())
    if not name:
        raise EdocError("양식 이름을 적어 주세요.")
    return await create_form(session, empty_definition(name, clean_code(code)))


async def load_samples(session: AsyncSession) -> int:
    """머리글이 겹치는 샘플은 건너뛴다. 새로 넣은 수를 돌려준다."""
    taken = set(await session.scalars(select(EdocForm.code)))
    added = [one for one in samples() if one["code"] not in taken]
    for definition in added:
        await create_form(session, definition)
    return len(added)


async def save_draft(session: AsyncSession, form: EdocForm, raw: object) -> EdocFormVersion:
    await session.execute(select(EdocForm.id).where(EdocForm.id == form.id).with_for_update())
    versions = list(
        await session.scalars(select(EdocFormVersion).where(EdocFormVersion.form_id == form.id))
    )
    definition = clean_definition(raw, [row.definition for row in versions])
    await _check_code(session, definition["code"], form.id)
    draft = next((row for row in versions if row.version is None), None)
    if draft is None:
        draft = EdocFormVersion(form_id=form.id, definition=definition)
        session.add(draft)
    draft.definition = definition
    if all(row.version is None for row in versions):
        form.name, form.code = definition["name"], definition["code"]
    await session.flush()
    return draft


async def publish(session: AsyncSession, form: EdocForm, raw: object, actor_id: int) -> None:
    draft = await save_draft(session, form, raw)
    active = set(await session.scalars(select(User.id).where(User.status == "active")))
    departments = set(await session.scalars(select(Department.id)))
    check_publish(draft.definition, active, departments)
    finder = await HeadFinder.load(session)
    for step in draft.definition["steps"]:
        if step["assign"] == "dept_head":
            head, _ = finder.find(step["department_id"], 0)
            if head is None:
                raise EdocError(
                    f"'{step['label']}': {finder.names[step['department_id']]}에 부서장이 없습니다."
                    " 조직 관리에서 먼저 지정해 주세요."
                )
    handoff = draft.definition["handoff"]
    if handoff:
        for one in handoff["departments"]:
            if not await default_receivers(session, one):
                raise EdocError(
                    f"승인 후 전달: {finder.names[one]}에 접수자나 부서장이 없습니다."
                    " 조직 관리에서 먼저 지정해 주세요."
                )
    latest = await session.scalar(
        select(func.max(EdocFormVersion.version)).where(EdocFormVersion.form_id == form.id)
    )
    draft.version = (latest or 0) + 1
    draft.published_by = actor_id
    draft.published_at = datetime.now(UTC)
    form.name, form.code = draft.definition["name"], draft.definition["code"]
    record_audit(
        session,
        actor_id=actor_id,
        action="edoc.form_publish",
        target_type="edoc_form",
        target_id=form.id,
        version=draft.version,
        name=form.name,
    )
    await session.flush()


async def delete_form(session: AsyncSession, form: EdocForm) -> None:
    if await published_version(session, form.id) is not None:
        raise EdocError("한 번 발행한 양식은 지울 수 없습니다. 대신 중지해 주세요.")
    await session.execute(delete(EdocFormVersion).where(EdocFormVersion.form_id == form.id))
    await session.delete(form)


async def own_departments(session: AsyncSession, user_id: int) -> list[Department]:
    """내 소속. 주 소속이 맨 앞이다."""
    return list(
        await session.scalars(
            select(Department)
            .join(UserDepartment, UserDepartment.department_id == Department.id)
            .where(UserDepartment.user_id == user_id)
            .order_by(UserDepartment.is_primary.desc(), Department.name)
        )
    )


async def allowed_departments(
    session: AsyncSession, definition: Mapping, user_id: int
) -> list[Department]:
    """이 양식으로 기안할 수 있는 내 소속. 양식이 정한 소속의 하위 소속도 된다."""
    own = await own_departments(session, user_id)
    if not definition["departments"]:
        return own
    finder = await HeadFinder.load(session)
    wanted = set(definition["departments"])
    return [row for row in own if wanted & set(finder.chain(row.id))]


async def available_forms(
    session: AsyncSession, user_id: int
) -> list[tuple[EdocForm, EdocFormVersion]]:
    """내가 기안할 수 있는 양식."""
    found = []
    forms = await session.scalars(
        select(EdocForm).where(EdocForm.active).order_by(EdocForm.name, EdocForm.id)
    )
    for form in list(forms):
        version = await published_version(session, form.id)
        if version is None:
            continue
        definition = version.definition
        if not definition["departments"] or await allowed_departments(session, definition, user_id):
            found.append((form, version))
    return found
