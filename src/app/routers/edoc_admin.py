"""전자결재 관리(edoc_channel.md 4절). 양식 만들기, 멈춘 결재, 결재 관리자 지정."""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from app.core.db import SessionDep
from app.core.deps import AdminUser, AuthzDep, current_user, require_admin
from app.core.markdown import render_markdown
from app.models import Department, EdocForm
from app.routers.edoc import Search, failed, page, redirect
from app.services import edoc as engine
from app.services import edoc_forms as forms
from app.services import edoc_rules as rules
from app.services.approvals import people_rows, search_people
from app.services.audit import record_audit
from app.services.edoc_rules import EdocError
from app.services.flow_rules import MAX_OPTIONS
from app.services.flow_views import field_inputs
from app.services.org import HeadFinder
from app.services.realtime import publish_counts

MAX_SETTINGS = 500_000
REFRESH = {"HX-Refresh": "true"}


async def require_manager(authz: AuthzDep) -> None:
    if not await authz.is_edoc_manager():
        raise HTTPException(status.HTTP_403_FORBIDDEN, "결재 관리자만 할 수 있습니다.")


router = APIRouter(
    tags=["edoc"],
    include_in_schema=False,
    dependencies=[Depends(current_user), Depends(require_manager)],
)
admin_router = APIRouter(
    tags=["edoc"], include_in_schema=False, dependencies=[Depends(require_admin)]
)


async def get_form(session, form_id: int) -> EdocForm:
    form = await session.get(EdocForm, form_id)
    if form is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "양식을 찾을 수 없습니다.")
    return form


def parse_data(data: str) -> object:
    if len(data) > MAX_SETTINGS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "설정이 너무 큽니다.")
    try:
        return json.loads(data)
    except ValueError as error:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "설정 형식이 맞지 않습니다.") from error


@router.get("/admin/edoc-forms", response_class=HTMLResponse)
async def form_list(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    return await page(
        request,
        authz,
        "admin_edoc_forms.html",
        active_tab="more",
        rows=await forms.form_rows(session),
        stalled=await engine.stalled(session),
    )


@router.post("/admin/edoc-forms")
async def create_form(
    session: SessionDep,
    name: Annotated[str, Form(max_length=100)] = "",
    code: Annotated[str, Form(max_length=20)] = "",
) -> Response:
    try:
        form = await forms.new_form(session, name, code)
    except EdocError as error:
        raise failed(error) from error
    await session.commit()
    return redirect(f"/admin/edoc-forms/{form.id}")


@router.post("/admin/edoc-forms/samples")
async def load_samples(session: SessionDep) -> Response:
    try:
        added = await forms.load_samples(session)
    except EdocError as error:
        raise failed(error) from error
    if not added:
        raise HTTPException(status.HTTP_409_CONFLICT, "샘플 양식이 이미 모두 들어 있습니다.")
    await session.commit()
    return Response(headers=REFRESH)


@router.get("/admin/edoc-forms/people")
async def people(session: SessionDep, q: Search = "") -> list[dict[str, object]]:
    return await search_people(session, q)


@router.get("/admin/edoc-forms/{form_id}", response_class=HTMLResponse)
async def editor(
    request: Request, form_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    form = await get_form(session, form_id)
    draft = await forms.draft_version(session, form.id)
    published = await forms.published_version(session, form.id)
    definition = (draft or published).definition
    ids = {
        *definition["references"],
        *(one for step in definition["steps"] for one in step.get("people", [])),
    }
    finder = await HeadFinder.load(session)
    departments = list(await session.scalars(select(Department).order_by(Department.name)))
    return await page(
        request,
        authz,
        "admin_edoc_form.html",
        active_tab="more",
        form=form,
        draft=draft,
        published=published,
        editor={
            "definition": definition,
            "people": {row["id"]: row for row in await people_rows(session, sorted(ids))},
            "departments": [
                {
                    "id": row.id,
                    "name": " / ".join(finder.names[one] for one in finder.chain(row.id)[::-1]),
                    "hasHead": bool(row.head_id),
                }
                for row in departments
            ],
            "fieldKinds": rules.FIELD_KINDS,
            "columnKinds": rules.COLUMN_KINDS,
            "formulaOps": rules.FORMULA_OPS,
            "formulaResults": rules.FORMULA_RESULTS,
            "stepKinds": rules.STEP_KINDS,
            "assignKinds": rules.ASSIGN_KINDS,
            "pickScopes": rules.PICK_SCOPES,
            "personScopes": rules.PERSON_SCOPES,
            "visibilities": rules.VISIBILITIES,
            "handoffAssigns": rules.HANDOFF_ASSIGNS,
            "handoffKinds": rules.HANDOFF_KINDS,
            "unmappedKinds": sorted(rules.UNMAPPED_KINDS),
            "nextForms": await forms.next_choices(session, form),
            "limits": {
                "fields": rules.MAX_FIELDS,
                "columns": rules.MAX_COLUMNS,
                "steps": rules.MAX_STEPS,
                "options": MAX_OPTIONS,
                "people": rules.MAX_PEOPLE,
                "guide": rules.MAX_GUIDE,
            },
        },
    )


@router.post("/admin/edoc-forms/{form_id}/draft")
async def save_draft(form_id: int, session: SessionDep, data: Annotated[str, Form()]) -> Response:
    form = await get_form(session, form_id)
    try:
        await forms.save_draft(session, form, parse_data(data))
    except EdocError as error:
        raise failed(error) from error
    await session.commit()
    return Response(headers=REFRESH)


@router.post("/admin/edoc-forms/{form_id}/publish")
async def publish(
    form_id: int, session: SessionDep, authz: AuthzDep, data: Annotated[str, Form()]
) -> Response:
    form = await get_form(session, form_id)
    try:
        await forms.publish(session, form, parse_data(data), authz.user.id)
    except EdocError as error:
        raise failed(error) from error
    await session.commit()
    return Response(headers=REFRESH)


@router.post("/admin/edoc-forms/{form_id}/active")
async def set_active(
    form_id: int, session: SessionDep, authz: AuthzDep, active: Annotated[bool, Form()]
) -> Response:
    form = await get_form(session, form_id)
    if form.active != active:
        form.active = active
        record_audit(
            session,
            actor_id=authz.user.id,
            action="edoc.form_active",
            target_type="edoc_form",
            target_id=form.id,
            active=active,
        )
    await session.commit()
    return Response(headers=REFRESH)


@router.post("/admin/edoc-forms/{form_id}/delete")
async def delete_form(form_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    form = await get_form(session, form_id)
    try:
        await forms.delete_form(session, form)
    except EdocError as error:
        raise failed(error) from error
    record_audit(
        session,
        actor_id=authz.user.id,
        action="edoc.form_delete",
        target_type="edoc_form",
        target_id=form_id,
        name=form.name,
    )
    await session.commit()
    return redirect("/admin/edoc-forms")


async def next_name(session, definition: dict) -> str:
    """연계 결재의 다음 양식 이름."""
    setting = definition.get("handoff")
    if not setting or setting["kind"] != "next":
        return ""
    form = await session.get(EdocForm, setting["next_form_id"] or 0)
    return form.name if form else "양식을 정하지 않음"


def handoff_text(setting: dict | None, names: dict[int, str], following: str) -> str:
    if not setting:
        return "전달 없음(부서 내부 결재)"
    places = ", ".join(names.get(one, "") for one in setting["departments"])
    kind = rules.HANDOFF_KINDS[setting["kind"]]
    tail = f" → {following}" if following else ""
    if setting["assign"] == "fixed":
        return f"{kind} → {places or '부서를 정하지 않음'}{tail}"
    return f"{kind} → 기안자가 선택({places or '전체 부서'}){tail}"


@router.get("/admin/edoc-forms/{form_id}/preview", response_class=HTMLResponse)
async def preview(
    request: Request, form_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    """저장한 초안의 기안 화면. 입력한 값은 저장되지 않는다."""
    form = await get_form(session, form_id)
    version = await forms.draft_version(session, form.id) or await forms.published_version(
        session, form.id
    )
    definition = version.definition
    values = {row["key"]: row["template"] for row in definition["fields"] if row.get("template")}
    departments = list(await session.scalars(select(Department).order_by(Department.name)))
    names = {row.id: row.name for row in departments}
    ids = [one for step in definition["steps"] for one in step.get("people", [])]
    users = {row["id"]: row["name"] for row in await people_rows(session, ids)}
    line = []
    for step in definition["steps"]:
        detail = rules.ASSIGN_KINDS[step["assign"]]
        if step["assign"] == "dept_head":
            detail += f": {names.get(step['department_id'], '정하지 않음')}"
        elif step.get("people"):
            detail += ": " + ", ".join(users.get(one, "") for one in step["people"])
        line.append({"kind": rules.STEP_KINDS[step["kind"]], "label": step["label"], "who": detail})
    return await page(
        request,
        authz,
        "admin_edoc_preview.html",
        active_tab="more",
        form=form,
        definition=definition,
        guide_html=render_markdown(definition.get("guide", "")),
        inputs=await field_inputs(session, None, definition["fields"], values),
        all_departments=departments,
        line=line,
        handoff=handoff_text(
            definition.get("handoff"), names, await next_name(session, definition)
        ),
        people_url="/admin/edoc-forms/people",
    )


# 멈춘 결재 -------------------------------------------------------------------------------------


@router.post("/admin/edoc-steps/{step_id}/replace")
async def replace_person(
    step_id: int,
    session: SessionDep,
    authz: AuthzDep,
    new_id: Annotated[int | None, Form()] = None,
    reason: Annotated[str, Form(max_length=1000)] = "",
) -> Response:
    """비활성이 된 결재자를 바꾼다. 관리자는 문서 내용을 보지 못한다."""
    if new_id is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "새 결재자를 골라 주세요.")
    try:
        await engine.replace_person(session, step_id, new_id, authz.user.id, reason)
    except EdocError as error:
        raise failed(error) from error
    await publish_counts(session, [authz.user.id])
    await session.commit()
    return Response(headers=REFRESH)


# 결재 관리자 지정(시스템 관리자) --------------------------------------------------------------


@admin_router.get("/admin/edoc-managers", response_class=HTMLResponse)
async def managers_page(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    return await page(
        request,
        authz,
        "admin_edoc_managers.html",
        active_tab="more",
        managers=await forms.designated_managers(session),
    )


@admin_router.get("/admin/edoc-managers/people")
async def manager_candidates(
    session: SessionDep, user: AdminUser, q: Annotated[str, Query(max_length=100)] = ""
) -> list[dict[str, object]]:
    return await search_people(session, q, [user.id])


@admin_router.post("/admin/edoc-managers")
async def add_managers(
    session: SessionDep,
    user: AdminUser,
    people: Annotated[list[int] | None, Form()] = None,
) -> Response:
    try:
        added = await forms.add_managers(session, people or [], user.id)
    except EdocError as error:
        raise failed(error) from error
    for user_id in sorted(added):
        record_audit(
            session,
            actor_id=user.id,
            action="edoc.manager_add",
            target_type="user",
            target_id=user_id,
        )
    await publish_counts(session, added)
    await session.commit()
    return redirect("/admin/edoc-managers")


@admin_router.post("/admin/edoc-managers/{user_id}/delete")
async def remove_manager(user_id: int, session: SessionDep, user: AdminUser) -> Response:
    if await forms.remove_manager(session, user_id):
        record_audit(
            session,
            actor_id=user.id,
            action="edoc.manager_remove",
            target_type="user",
            target_id=user_id,
        )
    await publish_counts(session, [user_id])
    await session.commit()
    return redirect("/admin/edoc-managers")
