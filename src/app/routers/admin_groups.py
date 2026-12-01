"""시스템 관리자의 그룹 관리. 그룹을 만들고 관리자를 지정하는 데까지 맡는다."""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import SessionDep
from app.core.deps import AdminUser, require_admin
from app.core.templating import fragment, templates
from app.models import GroupManager, User, WorkspaceGroup
from app.services.audit import record_audit
from app.services.bulk_import import (
    GROUP_SPECS,
    download,
    export_groups,
    import_groups,
    run_import,
)
from app.services.ordering import Direction, move, next_group_order
from app.services.spreadsheet import MAX_FILE_BYTES

router = APIRouter(
    prefix="/admin", tags=["groups"], include_in_schema=False, dependencies=[Depends(require_admin)]
)

REFRESH = {"HX-Refresh": "true"}
NameField = Annotated[str, Form(min_length=1, max_length=100)]
ImportMode = Annotated[str, Form(alias="mode", pattern="^(check|apply)$")]


async def get_group(session: AsyncSession, group_id: int) -> WorkspaceGroup:
    group = await session.get(WorkspaceGroup, group_id)
    # 메일 같은 시스템 그룹은 관리하지 않는다.
    if group is None or group.is_system:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "그룹을 찾을 수 없습니다.")
    return group


@router.get("/groups", response_class=HTMLResponse)
async def groups_page(request: Request, session: SessionDep, user: AdminUser) -> HTMLResponse:
    groups = await session.scalars(
        select(WorkspaceGroup)
        .where(WorkspaceGroup.is_system.is_(False))
        .order_by(WorkspaceGroup.sort_order, WorkspaceGroup.id)
    )
    return templates.TemplateResponse(
        request,
        "admin_groups.html",
        {"user": user, "groups": list(groups), "active_tab": "more"},
    )


@router.post("/groups")
async def create_group(session: SessionDep, user: AdminUser, name: NameField) -> Response:
    group = WorkspaceGroup(
        name=name.strip(), created_by=user.id, sort_order=await next_group_order(session)
    )
    session.add(group)
    await session.flush()
    record_audit(
        session,
        actor_id=user.id,
        action="group.create",
        target_type="group",
        target_id=group.id,
        name=group.name,
    )
    await session.commit()
    return Response(headers={"HX-Redirect": f"/admin/groups/{group.id}"})


@router.post("/groups/{group_id}/move")
async def move_group(
    group_id: int,
    session: SessionDep,
    user: AdminUser,
    direction: Annotated[Direction, Form()],
) -> Response:
    """그룹 순서는 모든 사람에게 같다. 보관한 그룹도 관리 목록에 보이므로 함께 센다."""
    group = await get_group(session, group_id)
    groups = await session.scalars(
        select(WorkspaceGroup)
        .where(WorkspaceGroup.is_system.is_(False))
        .order_by(WorkspaceGroup.sort_order, WorkspaceGroup.id)
        .with_for_update()
    )
    if move(list(groups), group.id, direction):
        record_audit(
            session,
            actor_id=user.id,
            action="group.move",
            target_type="group",
            target_id=group.id,
            name=group.name,
            direction=direction,
        )
    await session.commit()
    return Response(headers=REFRESH)


@router.get("/groups/export.xlsx")
async def groups_export(session: SessionDep) -> Response:
    return download(await export_groups(session), "barochannel-groups")


@router.post("/groups/import", response_class=HTMLResponse)
async def groups_import(
    session: SessionDep,
    admin: AdminUser,
    file: Annotated[UploadFile, File()],
    mode: ImportMode = "check",
) -> HTMLResponse:
    data = await file.read(MAX_FILE_BYTES + 1)
    report = await run_import(session, admin, data, GROUP_SPECS, import_groups, mode == "apply")
    return fragment("partials/import_report.html", report=report)


@router.get("/groups/{group_id}", response_class=HTMLResponse)
async def group_page(
    request: Request, group_id: int, session: SessionDep, user: AdminUser
) -> HTMLResponse:
    group = await get_group(session, group_id)
    managers = list(
        await session.scalars(
            select(User)
            .join(GroupManager, GroupManager.user_id == User.id)
            .where(GroupManager.group_id == group.id)
            .order_by(User.name)
        )
    )
    manager_ids = {manager.id for manager in managers}
    users = await session.scalars(select(User).where(User.status == "active").order_by(User.name))
    return templates.TemplateResponse(
        request,
        "admin_group.html",
        {
            "user": user,
            "active_tab": "more",
            "group": group,
            "managers": managers,
            "candidates": [item for item in users if item.id not in manager_ids],
        },
    )


@router.post("/groups/{group_id}")
async def update_group(
    group_id: int, session: SessionDep, user: AdminUser, name: NameField
) -> Response:
    group = await get_group(session, group_id)
    before = group.name
    group.name = name.strip()
    record_audit(
        session,
        actor_id=user.id,
        action="group.update",
        target_type="group",
        target_id=group.id,
        before=before,
        after=group.name,
    )
    await session.commit()
    return Response(headers=REFRESH)


@router.post("/groups/{group_id}/archive")
async def toggle_archive(group_id: int, session: SessionDep, user: AdminUser) -> Response:
    group = await get_group(session, group_id)
    group.archived_at = None if group.archived_at else datetime.now(UTC)
    record_audit(
        session,
        actor_id=user.id,
        action="group.archive" if group.archived_at else "group.unarchive",
        target_type="group",
        target_id=group.id,
    )
    await session.commit()
    return Response(headers=REFRESH)


@router.post("/groups/{group_id}/managers")
async def add_manager(
    group_id: int, session: SessionDep, admin: AdminUser, user_id: Annotated[int, Form()]
) -> Response:
    group = await get_group(session, group_id)
    target = await session.get(User, user_id)
    if target is None or not target.is_active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "사용자를 찾을 수 없습니다.")
    await session.execute(
        insert(GroupManager).values(group_id=group.id, user_id=user_id).on_conflict_do_nothing()
    )
    record_audit(
        session,
        actor_id=admin.id,
        action="group.manager_add",
        target_type="group",
        target_id=group.id,
        user_id=user_id,
    )
    await session.commit()
    return Response(headers=REFRESH)


@router.post("/groups/{group_id}/managers/{user_id}/delete")
async def remove_manager(
    group_id: int, user_id: int, session: SessionDep, admin: AdminUser
) -> Response:
    group = await get_group(session, group_id)
    manager = await session.get(GroupManager, (group.id, user_id))
    if manager is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "그룹 관리자가 아닙니다.")
    await session.delete(manager)
    record_audit(
        session,
        actor_id=admin.id,
        action="group.manager_remove",
        target_type="group",
        target_id=group.id,
        user_id=user_id,
    )
    await session.commit()
    return Response(headers=REFRESH)
