"""부서장과 기본 접수자(edoc_channel.md 3절)."""

from collections.abc import Iterable

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Department, DepartmentReceiver, User, UserDepartment
from app.services.audit import record_audit


class RoleError(ValueError):
    """부서장·접수자 지정이 규칙에 맞지 않을 때. 문구를 그대로 보여 준다."""


async def team_ids(session: AsyncSession, department_id: int) -> set[int]:
    """그 소속의 활성 팀원. 하위 소속의 팀원은 넣지 않는다."""
    return set(
        await session.scalars(
            select(User.id)
            .join(UserDepartment, UserDepartment.user_id == User.id)
            .where(UserDepartment.department_id == department_id, User.status == "active")
        )
    )


async def receivers(session: AsyncSession) -> dict[int, set[int]]:
    found: dict[int, set[int]] = {}
    for row in await session.scalars(select(DepartmentReceiver)):
        found.setdefault(row.department_id, set()).add(row.user_id)
    return found


async def set_roles(
    session: AsyncSession,
    department: Department,
    head_id: int | None,
    receiver_ids: Iterable[int],
    actor_id: int,
    **detail: object,
) -> None:
    """부서장과 접수자를 정한다. 바뀐 것이 없으면 기록도 남기지 않는다."""
    wanted = set(receiver_ids)
    team = await team_ids(session, department.id)
    if (wanted | ({head_id} if head_id else set())) - team:
        raise RoleError("부서장과 접수자는 그 소속의 활성 팀원이어야 합니다.")
    current = set(
        await session.scalars(
            select(DepartmentReceiver.user_id).where(
                DepartmentReceiver.department_id == department.id
            )
        )
    )
    if head_id == department.head_id and wanted == current:
        return
    before = {"head_id": department.head_id, "receivers": sorted(current)}
    department.head_id = head_id
    await session.execute(
        delete(DepartmentReceiver).where(DepartmentReceiver.department_id == department.id)
    )
    session.add_all(
        DepartmentReceiver(department_id=department.id, user_id=user_id)
        for user_id in sorted(wanted)
    )
    record_audit(
        session,
        actor_id=actor_id,
        action="department.roles",
        target_type="department",
        target_id=department.id,
        before=before,
        after={"head_id": head_id, "receivers": sorted(wanted)},
        **detail,
    )


async def release_roles(
    session: AsyncSession, user: User, actor_id: int, **detail: object
) -> list[str]:
    """소속에서 빠졌거나 비활성이 된 사람을 부서장과 접수자에서 뺀다. 빠진 소속 이름을 돌려준다."""
    await session.flush()
    mine = set()
    if user.is_active:
        mine = set(
            await session.scalars(
                select(UserDepartment.department_id).where(UserDepartment.user_id == user.id)
            )
        )
    lost = list(
        await session.scalars(
            select(Department).where(
                Department.id.not_in(mine),
                (Department.head_id == user.id)
                | Department.id.in_(
                    select(DepartmentReceiver.department_id).where(
                        DepartmentReceiver.user_id == user.id
                    )
                ),
            )
        )
    )
    if not lost:
        return []
    ids = [department.id for department in lost]
    await session.execute(
        delete(DepartmentReceiver).where(
            DepartmentReceiver.user_id == user.id, DepartmentReceiver.department_id.in_(ids)
        )
    )
    for department in lost:
        before = {"head_id": department.head_id}
        if department.head_id == user.id:
            await session.execute(
                update(Department).where(Department.id == department.id).values(head_id=None)
            )
            department.head_id = None
        record_audit(
            session,
            actor_id=actor_id,
            action="department.roles",
            target_type="department",
            target_id=department.id,
            before=before,
            after={"head_id": department.head_id},
            user_id=user.id,
            reason="소속에서 빠지거나 비활성이 됨",
            **detail,
        )
    return [department.name for department in lost]


class HeadFinder:
    """소속에서 위로 올라가며 부서장을 찾는다. 소속 트리는 한 번만 읽는다."""

    def __init__(
        self, parents: dict[int, int | None], heads: dict[int, int], names: dict[int, str]
    ) -> None:
        self.parents = parents
        self.heads = heads
        self.names = names

    @classmethod
    async def load(cls, session: AsyncSession) -> "HeadFinder":
        rows = list(await session.scalars(select(Department)))
        active = set(
            await session.scalars(
                select(User.id).where(
                    User.status == "active",
                    User.id.in_([row.head_id for row in rows if row.head_id]),
                )
            )
        )
        return cls(
            {row.id: row.parent_id for row in rows},
            {row.id: row.head_id for row in rows if row.head_id in active},
            {row.id: row.name for row in rows},
        )

    def chain(self, department_id: int | None) -> list[int]:
        found: list[int] = []
        while department_id is not None and department_id not in found:
            found.append(department_id)
            department_id = self.parents.get(department_id)
        return found

    def find(self, department_id: int | None, drafter_id: int) -> tuple[int | None, bool]:
        """(부서장, 기안자 때문에 비었는지). 기안자 본인은 건너뛰고 상위 소속에서 찾는다."""
        skipped = False
        for one in self.chain(department_id):
            head = self.heads.get(one)
            if head == drafter_id:
                skipped = True
            elif head is not None:
                return head, False
        return None, skipped
