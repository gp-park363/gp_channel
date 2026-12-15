"""전자결재 화면(edoc_channel.md 10절). 결재함, 기안, 문서와 쓰레드, 처리."""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select, update
from starlette.datastructures import UploadFile

from app.core.config import get_settings
from app.core.db import SessionDep
from app.core.deps import AuthzDep, current_user
from app.core.markdown import render_markdown
from app.core.templating import fragment, templates
from app.models import (
    EDOC_STATUSES,
    EDOC_STEP_KINDS,
    Channel,
    Department,
    Edoc,
    EdocForm,
    EdocFormVersion,
    MentionAck,
    Post,
    User,
)
from app.routers.flows import Submitted, read_form
from app.routers.posts import (
    MENTION_CANDIDATES,
    Files,
    apply_mentions,
    check_upload_size,
    require_content,
    store_attachments,
)
from app.routers.suggest import save_revision
from app.services import edoc as engine
from app.services import edoc_forms as forms
from app.services import edoc_handoff as handoff
from app.services import suggest as suggestions
from app.services.approvals import people_rows, primary_departments, search_people
from app.services.audit import record_audit
from app.services.dispatch import copy_files
from app.services.edoc_rules import MAX_PEOPLE, EdocError, clean_line, parse_values, pass_values
from app.services.flow_rules import carry_values, dropped_labels
from app.services.flow_views import field_inputs
from app.services.navigation import build_navigation
from app.services.org import team_ids
from app.services.permissions import edoc_is_open, edoc_participants
from app.services.realtime import publish_counts
from app.services.thread_reads import mark_read, new_reply_counts

router = APIRouter(tags=["edoc"], include_in_schema=False, dependencies=[Depends(current_user)])

MAX_BODY_LENGTH = 50_000
Search = Annotated[str, Query(max_length=100)]


def not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "문서를 찾을 수 없습니다.")


def bad(message: str) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, message)


def failed(error: EdocError) -> HTTPException:
    code = status.HTTP_409_CONFLICT if error.stale else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, str(error))


def redirect(url: str) -> Response:
    return Response(headers={"HX-Redirect": url})


async def page(request: Request, authz, template: str, **context) -> HTMLResponse:
    # 왼쪽 결재함 목록(edoc_sidebar.html)은 결재 화면에만 있고 양식 관리에는 없다.
    if template.startswith("edoc"):
        context = {
            "box": None,
            "kind": engine.ALL,
            "menus": engine.MENUS,
            "marks": await engine.menu_marks(authz.session, authz.user.id),
            **context,
        }
    return templates.TemplateResponse(
        request,
        template,
        {
            "user": authz.user,
            "navigation": await build_navigation(authz),
            "active_tab": "edoc",
            "root_tab": True,
            "is_manager": await authz.is_edoc_manager(),
            "statuses": EDOC_STATUSES,
            "step_kinds": EDOC_STEP_KINDS,
            **context,
        },
    )


# 결재함 ----------------------------------------------------------------------------------------


@router.get("/edoc", response_class=HTMLResponse)
async def index(
    request: Request,
    session: SessionDep,
    authz: AuthzDep,
    box: Annotated[str, Query(max_length=20)] = "todo",
    kind: Annotated[str, Query(max_length=20)] = engine.ALL,
    q: Search = "",
    page_no: Annotated[int, Query(alias="page", ge=1, le=10_000)] = 1,
) -> HTMLResponse:
    if box not in engine.MENUS:
        box, kind = "todo", engine.ALL
    if kind not in engine.KINDS[box]:
        kind = engine.ALL
    rows, has_more = await engine.menu_rows(session, box, kind, authz.user.id, q=q, page=page_no)
    return await page(
        request,
        authz,
        "edoc_list.html",
        rows=rows,
        has_more=has_more,
        page_no=page_no,
        box=box,
        kind=kind,
        kinds=engine.KINDS[box],
        q=q,
    )


# 기안 ------------------------------------------------------------------------------------------


async def usable_form(session, authz, form_id: int) -> tuple[EdocForm, EdocFormVersion]:
    """내가 지금 기안할 수 있는 양식."""
    form = await session.get(EdocForm, form_id)
    version = await forms.published_version(session, form_id) if form else None
    if form is None or version is None or not form.active:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "사용할 수 없는 양식입니다.")
    definition = version.definition
    if definition["departments"] and not await forms.allowed_departments(
        session, definition, authz.user.id
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "이 양식으로 기안할 수 없습니다.")
    return form, version


def carry_line(definition: dict, line: object) -> list[dict]:
    """임시저장한 결재선을 지금 판에 맞춘다. 맞지 않으면 남은 단계의 고른 사람만 이어 쓴다."""
    try:
        return clean_line(line, definition)
    except EdocError:
        picked = {
            item.get("key"): item.get("people", []) for item in line if isinstance(item, dict)
        }
        raw = [{"key": s["key"], "people": picked.get(s["key"], [])} for s in definition["steps"]]
        try:
            return clean_line(raw, definition)
        except EdocError:
            return clean_line(None, definition)


async def chain_of(session, authz, edoc: Edoc) -> list[handoff.ChainItem]:
    async def readable(post_id: int) -> bool:
        return (await authz.edoc_access(post_id)).read

    return await handoff.chain(session, edoc, readable)


async def form_page(
    request: Request,
    session,
    authz,
    form: EdocForm,
    version: EdocFormVersion,
    *,
    post: Post | None = None,
    edoc: Edoc | None = None,
) -> HTMLResponse:
    definition = version.definition
    departments = await forms.allowed_departments(session, definition, authz.user.id)
    values = {row["key"]: row["template"] for row in definition["fields"] if row.get("template")}
    department_id = departments[0].id if departments else None
    line, references, dropped, loose = None, [], [], []
    original = await session.get(Edoc, edoc.revision_of) if edoc and edoc.revision_of else None
    if edoc is not None:
        old = await session.get(EdocFormVersion, edoc.version_id)
        values = carry_values(old.definition["fields"], definition["fields"], edoc.values)
        dropped = dropped_labels(old.definition["fields"], definition["fields"], edoc.values)
        if edoc.department_id in {row.id for row in departments}:
            department_id = edoc.department_id
        line = edoc.plan.get("line")
        references = edoc.plan.get("references", [])
        # 항목이 사라져 갈 곳이 없어진 파일도 일반 첨부로 남긴다.
        used = engine.field_files(definition["fields"], values)
        loose = [row for row in await engine.attachments(session, post.id) if row.id not in used]
    rows = await engine.resolve_line(
        session, definition, carry_line(definition, line), authz.user.id, department_id
    )
    return await page(
        request,
        authz,
        "edoc_form.html",
        box="draft" if post else None,
        form=form,
        version=version,
        definition=definition,
        guide_html=render_markdown(definition.get("guide", "")),
        post=post,
        departments=departments,
        department_id=department_id,
        all_departments=list(await session.scalars(select(Department).order_by(Department.name))),
        inputs=await field_inputs(session, post.id if post else None, definition["fields"], values),
        files=loose,
        dropped=dropped,
        planner=await engine.planner_steps(session, rows),
        references=await people_rows(session, references),
        fixed_references=await people_rows(session, definition["references"]),
        people_url=f"/edoc/forms/{form.id}/people",
        max_people=MAX_PEOPLE,
        chain=await chain_of(session, authz, original or edoc) if edoc else [],
        original=original,
        handoff=await handoff_form(
            session,
            definition.get("handoff"),
            (edoc.plan.get("handoff") if edoc else None) or {},
            f"/edoc/forms/{form.id}/receivers",
        ),
    )


async def handoff_form(session, setting: dict | None, plan: dict, url: str) -> dict | None:
    """접수 부서와 접수자를 고르는 칸. 기안 화면과 다시 보내기가 함께 쓴다."""
    if not setting:
        return None
    departments = handoff.choices(
        setting, list(await session.scalars(select(Department).order_by(Department.name)))
    )
    fixed = setting["assign"] == "fixed"
    chosen = departments[0].id if fixed and departments else plan.get("department_id")
    return {
        "departments": departments,
        "fixed": fixed,
        "department_id": chosen,
        "pick_person": setting["pick_person"],
        "people": plan.get("people") or [],
        "url": url,
    }


def read_handoff(form, setting: dict | None) -> dict | None:
    if not setting:
        return None
    chosen = form_ids([form.get("handoff_department")])
    return {
        "department_id": chosen[0] if chosen else None,
        "people": form_ids(form.getlist("handoff_people")),
    }


async def receiver_rows(session, setting: dict | None, department_id: int) -> dict:
    """그 부서의 기본 접수자 이름과, 접수자를 고를 수 있으면 팀원."""
    if not setting:
        raise not_found()
    departments = list(await session.scalars(select(Department)))
    if department_id not in {row.id for row in handoff.choices(setting, departments)}:
        raise bad("고를 수 없는 접수 부서입니다.")
    default = await people_rows(
        session, sorted(await handoff.default_receivers(session, department_id))
    )
    team = []
    if setting["pick_person"]:
        team = await people_rows(session, sorted(await team_ids(session, department_id)))
    return {
        "default": [row["name"] for row in default],
        "team": [{"id": row["id"], "name": row["name"]} for row in team],
    }


@router.get("/edoc/forms/{form_id}/receivers")
async def form_receivers(
    form_id: int, department_id: int, session: SessionDep, authz: AuthzDep
) -> dict:
    _, version = await usable_form(session, authz, form_id)
    return await receiver_rows(session, version.definition.get("handoff"), department_id)


@router.get("/edoc/new", response_class=HTMLResponse)
async def choose_form(request: Request, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    return await page(
        request,
        authz,
        "edoc_new.html",
        choices=await forms.available_forms(session, authz.user.id),
    )


@router.get("/edoc/new/{form_id}", response_class=HTMLResponse)
async def new(request: Request, form_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    form, version = await usable_form(session, authz, form_id)
    return await form_page(request, session, authz, form, version)


@router.get("/edoc/forms/{form_id}/line")
async def line(
    form_id: int, session: SessionDep, authz: AuthzDep, department_id: int | None = None
) -> list[dict]:
    """기안 부서를 바꿨을 때의 결재선."""
    _, version = await usable_form(session, authz, form_id)
    definition = version.definition
    allowed = await forms.allowed_departments(session, definition, authz.user.id)
    if department_id not in {row.id for row in allowed}:
        raise bad("기안 부서를 확인해 주세요.")
    rows = await engine.resolve_line(
        session, definition, clean_line(None, definition), authz.user.id, department_id
    )
    return await engine.planner_steps(session, rows)


@router.get("/edoc/forms/{form_id}/people")
async def form_people(
    form_id: int,
    session: SessionDep,
    authz: AuthzDep,
    q: Search = "",
    step: Annotated[str, Query(max_length=10)] = "",
    field: Annotated[str, Query(max_length=10)] = "",
) -> list[dict[str, object]]:
    """결재자와 사용자 항목의 후보. 양식이 정한 범위에서만 찾는다(저장할 때 다시 검사한다)."""
    _, version = await usable_form(session, authz, form_id)
    definition = version.definition
    found = next((one for one in definition["steps"] if one["key"] == step), None)
    spec = next((one for one in definition["fields"] if one["key"] == field), None)
    scope = (found or spec or {}).get("scope")
    within = None
    if scope == "department":
        within = set()
        for row in await forms.allowed_departments(session, definition, authz.user.id):
            within |= await team_ids(session, row.id)
    elif scope == "list":
        within = found["people"]
    elif scope == "listed":
        within = await team_ids(session, spec["department_id"])
    # 결재선에는 기안자 본인을 넣을 수 없다.
    return await search_people(session, q, [] if spec else [authz.user.id], within)


@router.get("/edoc/people")
async def people(session: SessionDep, authz: AuthzDep, q: Search = "") -> list[dict[str, object]]:
    """참조자와 더하는 결재자의 후보."""
    return await search_people(session, q, [authz.user.id])


def form_ids(values: list) -> list[int]:
    return list(
        dict.fromkeys(
            int(one)
            for one in values
            if isinstance(one, str) and one.isascii() and one.isdigit() and len(one) < 10
        )
    )


def read_line(submitted: Submitted, definition: dict) -> list[dict]:
    raw = submitted.form.get("line")
    if not isinstance(raw, str) or not raw:
        return clean_line(None, definition)
    if len(raw) > 20_000:
        raise EdocError("결재선의 형식이 맞지 않습니다.")
    try:
        parsed = json.loads(raw)
    except ValueError as error:
        raise EdocError("결재선의 형식이 맞지 않습니다.") from error
    return clean_line(parsed, definition)


async def check_people(session, parsed, department_id: int | None) -> None:
    """고른 사람이 활성이고 항목이 정한 범위에 드는지, 고른 부서가 있는지 본다."""
    for spec, ids in parsed.people:
        if spec["scope"] == "listed":
            allowed = await team_ids(session, spec["department_id"])
        elif spec["scope"] == "department":
            allowed = await team_ids(session, department_id) if department_id else set()
        else:
            allowed = set(
                await session.scalars(
                    select(User.id).where(User.id.in_(ids), User.status == "active")
                )
            )
        if set(ids) - allowed:
            raise EdocError(f"{spec['label']}: 고를 수 없는 사용자가 있습니다.")
    wanted = set(parsed.departments)
    if wanted - set(await session.scalars(select(Department.id).where(Department.id.in_(wanted)))):
        raise EdocError("없는 부서를 골랐습니다.")


async def save(
    session, authz, request: Request, version: EdocFormVersion, post: Post, edoc: Edoc
) -> Response:
    """임시저장과 상신. post와 edoc은 새로 만들었거나 잠근 임시저장이다."""
    user = authz.user
    fields = version.definition["fields"]
    submitted = await read_form(request, fields)
    submitting = submitted.form.get("action") == "submit"
    if str(submitted.form.get("version_id")) != str(version.id):
        raise EdocError("양식이 새로 발행되었습니다. 화면을 새로 고쳐 주세요.", stale=True)
    title = " ".join(str(submitted.form.get("title") or "").split())
    if not title or len(title) > 200:
        raise EdocError("제목을 200자까지 입력해 주세요.")

    allowed = await forms.allowed_departments(session, version.definition, user.id)
    chosen = form_ids([submitted.form.get("department_id")])
    department_id = chosen[0] if chosen else (allowed[0].id if allowed else None)
    if department_id is not None and department_id not in {row.id for row in allowed}:
        raise EdocError("기안 부서를 확인해 주세요.")

    old_version = await session.get(EdocFormVersion, edoc.version_id)
    previous = carry_values(old_version.definition["fields"], fields, edoc.values)
    current = {row.id: row for row in await engine.attachments(session, post.id)}
    owned = engine.field_files(fields, previous)
    kept = set()
    for spec in fields:
        if spec["kind"] == "file":
            own = set(previous.get(spec["key"], [])) & set(current)
            mine = [one for one in submitted.data.kept.get(spec["key"], []) if one in own]
            submitted.data.kept[spec["key"]] = mine
            kept |= set(mine)
    kept |= set(form_ids(submitted.form.getlist("k_files"))) & (set(current) - owned)
    loose = [
        one
        for one in submitted.form.getlist("files")
        if isinstance(one, UploadFile) and one.filename
    ]
    total = len(kept) + len(loose) + sum(len(files) for files in submitted.uploads.values())
    limit = get_settings().max_files_per_post
    if total > limit:
        raise EdocError(f"첨부는 {limit}개까지 가능합니다.")

    parsed = parse_values(fields, submitted.data, require=submitting)
    await check_people(session, parsed, department_id)
    references = form_ids(submitted.form.getlist("references"))
    if len(references) > MAX_PEOPLE:
        raise EdocError(f"참조자는 {MAX_PEOPLE}명까지입니다.")
    found = set(
        await session.scalars(
            select(User.id).where(User.id.in_(references), User.status == "active")
        )
    )
    if set(references) - found:
        raise EdocError("참조자에 없거나 비활성인 사용자가 있습니다.")
    plan = {
        "line": read_line(submitted, version.definition),
        "references": references,
        "handoff": read_handoff(submitted.form, version.definition.get("handoff")),
    }

    for key, files in submitted.uploads.items():
        if files:
            rows = await store_attachments(session, post, files)
            await session.flush()
            parsed.values[key] = [*parsed.values.get(key, []), *[row.id for row in rows]]
    await store_attachments(session, post, loose)
    now = datetime.now(UTC)
    for row in current.values():
        if row.id not in kept:
            row.deleted_at = now
            row.deleted_by = user.id
    edoc.version_id = version.id
    edoc.department_id = department_id
    edoc.values = parsed.values
    edoc.plan = plan
    post.title = title
    post.edited_at = now
    await session.flush()
    post.body_md = engine.body_text(
        await engine.value_views(session, post.id, fields, parsed.values)
    )
    if submitting:
        post.edited_at = None
        if edoc.revision_of is not None:
            edoc = await engine.resubmit(session, edoc, post, user)
        else:
            await engine.submit(session, edoc, post, user)
    await session.commit()
    return redirect(f"/edoc/{edoc.post_id}" if submitting else "/edoc?box=draft")


async def new_draft(
    session, user: User, version: EdocFormVersion, **fields: object
) -> tuple[Post, Edoc]:
    channel = await forms.edoc_channel(session, user.id)
    post = Post(channel_id=channel.id, author_id=user.id, title="", body_md="", is_draft=True)
    session.add(post)
    await session.flush()
    edoc = Edoc(post_id=post.id, version_id=version.id, drafter_id=user.id, **fields)
    edoc.status = "draft"
    edoc.values = edoc.values or {}
    edoc.plan = edoc.plan or {}
    session.add(edoc)
    await session.flush()
    return post, edoc


@router.post("/edoc/new/{form_id}", dependencies=[Depends(check_upload_size)])
async def create(request: Request, form_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    _, version = await usable_form(session, authz, form_id)
    post, edoc = await new_draft(session, authz.user, version)
    try:
        return await save(session, authz, request, version, post, edoc)
    except EdocError as error:
        raise failed(error) from error


# 문서 ------------------------------------------------------------------------------------------


async def visible_edoc(session, authz, post_id: int) -> tuple[Post, Edoc]:
    """볼 수 없는 문서는 있는지도 알리지 않는다."""
    post = await session.get(Post, post_id)
    edoc = await session.get(Edoc, post_id)
    if post is None or edoc is None or post.deleted_at is not None:
        raise not_found()
    if not (await authz.edoc_access(post_id)).read:
        raise not_found()
    return post, edoc


async def own_draft(session, authz, post_id: int) -> tuple[Post, Edoc]:
    post, edoc = await visible_edoc(session, authz, post_id)
    edoc = await engine.lock_edoc(session, post.id)
    if edoc.drafter_id != authz.user.id or edoc.status != "draft" or post.deleted_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "상신한 문서는 고칠 수 없습니다.")
    return post, edoc


async def form_of(session, edoc: Edoc) -> tuple[EdocForm, EdocFormVersion]:
    version = await session.get(EdocFormVersion, edoc.version_id)
    return await session.get(EdocForm, version.form_id), version


@router.get("/edoc/{post_id}", response_class=HTMLResponse)
async def read(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    box: Annotated[str, Query(max_length=20)] = "",
    kind: Annotated[str, Query(max_length=20)] = engine.ALL,
) -> Response:
    post, edoc = await visible_edoc(session, authz, post_id)
    user_id = authz.user.id
    if await engine.mark_seen(session, edoc, user_id):
        await publish_counts(session, [user_id])
        await session.commit()
    form, version = await form_of(session, edoc)
    fields = version.definition["fields"]
    steps = await engine.steps_of(session, post_id)
    references = await engine.reference_ids(session, post_id)
    rounds = await engine.past_rounds(session, edoc)
    ids = {edoc.drafter_id, *(step.user_id for step in steps)}
    ids |= {step.user_id for one in rounds for step in one.steps}
    names = {row.id: row for row in await session.scalars(select(User).where(User.id.in_(ids)))}
    used = engine.field_files(fields, edoc.values)
    department = await session.get(Department, edoc.department_id) if edoc.department_id else None
    # 원본은 같은 기안자의 문서라 링크를 그대로 보인다. 다른 사람에게는 열람 권한을 따로 본다.
    source = None
    if edoc.source_post_id and (await authz.edoc_access(edoc.source_post_id)).read:
        source = await session.get(Edoc, edoc.source_post_id)
    setting = version.definition.get("handoff")
    sent = await handoff.view(session, edoc, user_id)
    resend = None
    if sent and sent.can_resend:
        plan = edoc.plan.get("handoff") or {}
        resend = await handoff_form(session, setting, plan, f"/edoc/{post_id}/receivers")
    return await page(
        request,
        authz,
        "edoc.html",
        reading=True,
        box=box if box in engine.MENUS else None,
        kind=kind if kind in engine.KINDS.get(box, ()) else engine.ALL,
        sent=sent,
        chain=await chain_of(session, authz, edoc),
        resend=resend,
        rounds=rounds,
        revision=await engine.revision_draft(session, post_id),
        can_revise=await engine.can_revise(session, edoc),
        can_redraft=await can_redraft(session, edoc),
        copies=await copies_of(session, authz, post_id),
        post=post,
        edoc=edoc,
        form=form,
        definition=version.definition,
        drafter=names[edoc.drafter_id],
        department=department,
        steps=steps,
        people=names,
        places=await primary_departments(session, ids),
        references=await people_rows(session, references),
        views=await engine.value_views(session, post_id, fields, edoc.values),
        attachments=[
            row for row in await engine.attachments(session, post_id) if row.id not in used
        ],
        mine=engine.my_turn(edoc, steps, user_id),
        can_withdraw=engine.can_withdraw(edoc, steps, user_id),
        is_drafter=edoc.drafter_id == user_id,
        source=source,
        reply_count=await suggestions.reply_count(session, post_id),
        new_replies=(await new_reply_counts(session, [post_id], user_id)).get(post_id, 0),
        comment_length=engine.COMMENT_LENGTH,
    )


@router.get("/edoc/{post_id}/edit", response_class=HTMLResponse)
async def edit_page(
    request: Request, post_id: int, session: SessionDep, authz: AuthzDep
) -> HTMLResponse:
    post, edoc = await own_draft(session, authz, post_id)
    form, version = await form_of(session, edoc)
    form, version = await usable_form(session, authz, form.id)
    return await form_page(request, session, authz, form, version, post=post, edoc=edoc)


@router.post("/edoc/{post_id}/edit", dependencies=[Depends(check_upload_size)])
async def edit(request: Request, post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    post, edoc = await own_draft(session, authz, post_id)
    form, _ = await form_of(session, edoc)
    _, version = await usable_form(session, authz, form.id)
    try:
        return await save(session, authz, request, version, post, edoc)
    except EdocError as error:
        raise failed(error) from error


@router.post("/edoc/{post_id}/delete")
async def delete(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    post, edoc = await own_draft(session, authz, post_id)
    post.deleted_at = datetime.now(UTC)
    post.deleted_by = authz.user.id
    await session.commit()
    if edoc.revision_of is not None:
        return redirect(f"/edoc/{edoc.revision_of}")
    return redirect("/edoc?box=draft")


async def copies_of(session, authz, post_id: int) -> list[Edoc]:
    """이 문서를 복사해 다시 기안한 문서."""
    rows = await session.scalars(
        select(Edoc)
        .join(Post, Post.id == Edoc.post_id)
        .where(
            Edoc.source_post_id == post_id,
            Edoc.revision_of.is_(None),
            Edoc.status != "draft",
            Post.deleted_at.is_(None),
        )
        .order_by(Edoc.post_id)
    )
    return [row for row in rows if (await authz.edoc_access(row.post_id)).read]


async def can_redraft(session, edoc: Edoc) -> bool:
    """복사해서 새 문서로 기안할 수 있는가.

    승인된 뒤 전달을 종료한 문서와, 앞 문서를 다른 문서가 이어 가서 다시 상신할 수 없는 문서다.
    """
    if edoc.status in engine.REVISABLE:
        return not await engine.can_revise(session, edoc)
    last = await handoff.current(session, edoc.post_id)
    return last is not None and last.status == "ended"


@router.post("/edoc/{post_id}/redraft")
async def redraft(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """끝난 문서를 복사해 임시저장으로 만든다."""
    source_post, source = await visible_edoc(session, authz, post_id)
    if source.drafter_id != authz.user.id or not await can_redraft(session, source):
        raise HTTPException(status.HTTP_409_CONFLICT, "다시 기안할 수 있는 문서가 아닙니다.")
    post = await copy_draft(session, authz, source_post, source)
    await session.commit()
    return redirect(f"/edoc/{post.id}/edit")


@router.post("/edoc/{post_id}/revise")
async def revise(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """반려·회수된 문서를 고칠 임시저장을 만든다. 상신하면 이 문서의 다음 차수가 된다."""
    source_post, _ = await visible_edoc(session, authz, post_id)
    source = await engine.lock_edoc(session, post_id)
    if source.drafter_id != authz.user.id or not await engine.can_revise(session, source):
        raise HTTPException(status.HTTP_409_CONFLICT, "고쳐서 다시 상신할 수 없는 문서입니다.")
    found = await engine.revision_draft(session, post_id)
    if found is not None:
        return redirect(f"/edoc/{found.post_id}/edit")
    post = await copy_draft(session, authz, source_post, source, revision_of=source.post_id)
    await session.commit()
    return redirect(f"/edoc/{post.id}/edit")


async def copy_draft(session, authz, source_post: Post, source: Edoc, **links: object) -> Post:
    """문서를 복사한 임시저장."""
    form, old = await form_of(session, source)
    await usable_form(session, authz, form.id)
    fields = old.definition["fields"]
    post, edoc = await new_draft(
        session,
        authz.user,
        old,
        department_id=source.department_id,
        plan=dict(source.plan),
        source_post_id=source.post_id,
        **links,
    )
    copies = await copy_files(session, await engine.attachments(session, source_post.id), post.id)
    await session.flush()
    values = dict(source.values)
    for spec in fields:
        if spec["kind"] == "file" and spec["key"] in values:
            values[spec["key"]] = [copies[one].id for one in values[spec["key"]] if one in copies]
    # 양식이 새로 발행되었으면 고치기 화면이 새 판으로 옮긴다.
    edoc.values = values
    post.title, post.body_md = source_post.title, source_post.body_md
    await session.flush()
    return post


@router.post("/edoc/{post_id}/act")
async def act(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    action: Annotated[str, Form(pattern="^(approve|reject)$")],
    step_no: Annotated[int, Form()],
    comment: Annotated[str, Form(max_length=10_000)] = "",
) -> Response:
    await visible_edoc(session, authz, post_id)
    try:
        edoc = await engine.lock_edoc(session, post_id)
        await engine.act(session, edoc, authz.user.id, action, step_no, comment)
    except EdocError as error:
        raise failed(error) from error
    await session.commit()
    return redirect(f"/edoc/{post_id}")


@router.get("/edoc/{post_id}/receivers")
async def resend_receivers(
    post_id: int, department_id: int, session: SessionDep, authz: AuthzDep
) -> dict:
    _, edoc = await visible_edoc(session, authz, post_id)
    if edoc.drafter_id != authz.user.id:
        raise not_found()
    _, version = await form_of(session, edoc)
    return await receiver_rows(session, version.definition.get("handoff"), department_id)


@router.get("/edoc/{post_id}/team")
async def handoff_team(
    post_id: int, session: SessionDep, authz: AuthzDep, q: Search = ""
) -> list[dict[str, object]]:
    """담당자를 넘길 수 있는 접수 부서의 팀원."""
    _, edoc = await visible_edoc(session, authz, post_id)
    sent = await handoff.view(session, edoc, authz.user.id)
    if sent is None or not sent.can_transfer:
        raise not_found()
    team = await team_ids(session, sent.row.department_id)
    return await search_people(session, q, [sent.row.assignee_id or 0], team)


@router.post("/edoc/{post_id}/next")
async def draft_next(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    """연계 결재: 앞 문서의 값을 채운 다음 문서를 임시저장으로 만든다."""
    source_post, _ = await visible_edoc(session, authz, post_id)
    source = await engine.lock_edoc(session, post_id)
    sent = await handoff.view(session, source, authz.user.id)
    if sent is None or not sent.can_next:
        raise HTTPException(status.HTTP_409_CONFLICT, "다음 문서를 기안할 수 없습니다.")
    if sent.draft_id:
        return redirect(f"/edoc/{sent.draft_id}/edit")
    if sent.revise_id:
        return await revise(sent.revise_id, session, authz)
    _, old = await form_of(session, source)
    setting = old.definition["handoff"]
    _, version = await usable_form(session, authz, setting["next_form_id"])
    fields = version.definition["fields"]
    values = {row["key"]: row["template"] for row in fields if row.get("template")}
    values |= pass_values(setting["mapping"], old.definition["fields"], fields, source.values)
    post, _ = await new_draft(
        session,
        authz.user,
        version,
        department_id=sent.row.department_id,
        previous_post_id=source.post_id,
        values=values,
    )
    post.title = source_post.title
    await session.commit()
    return redirect(f"/edoc/{post.id}/edit")


@router.post("/edoc/{post_id}/handoff")
async def act_on_handoff(
    request: Request,
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    action: Annotated[str, Form(pattern="^(accept|return|finish|transfer|resend|end)$")],
    handoff_id: Annotated[int, Form()],
    comment: Annotated[str, Form(max_length=10_000)] = "",
    new_id: Annotated[int | None, Form()] = None,
) -> Response:
    """전달받은 문서의 접수, 반송, 처리 완료, 넘기기와 기안자의 다시 보내기, 종료."""
    await visible_edoc(session, authz, post_id)
    user_id = authz.user.id
    try:
        edoc = await engine.lock_edoc(session, post_id)
        if action == "accept":
            await handoff.accept(session, edoc, handoff_id, user_id)
        elif action == "return":
            await handoff.send_back(session, edoc, handoff_id, user_id, comment)
        elif action == "finish":
            await handoff.finish(session, edoc, handoff_id, user_id, comment)
        elif action == "transfer":
            await handoff.transfer(session, edoc, handoff_id, user_id, new_id)
        elif action == "end":
            await handoff.end(session, edoc, handoff_id, user_id)
        else:
            _, version = await form_of(session, edoc)
            setting = version.definition["handoff"]
            plan = read_handoff(await request.form(), setting)
            await handoff.resend(session, edoc, setting, handoff_id, user_id, plan)
    except EdocError as error:
        raise failed(error) from error
    await session.commit()
    return redirect(f"/edoc/{post_id}")


@router.post("/edoc/{post_id}/withdraw")
async def withdraw(post_id: int, session: SessionDep, authz: AuthzDep) -> Response:
    await visible_edoc(session, authz, post_id)
    try:
        await engine.withdraw(session, await engine.lock_edoc(session, post_id), authz.user.id)
    except EdocError as error:
        raise failed(error) from error
    await session.commit()
    response = redirect(f"/edoc/{post_id}")
    response.headers["HX-Trigger"] = json.dumps(
        {"baro-toast": "문서를 회수했습니다. 고쳐서 다시 상신할 수 있습니다."}
    )
    return response


# 대화 ------------------------------------------------------------------------------------------


@router.get("/edoc/{post_id}/thread", response_class=HTMLResponse)
async def thread(post_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """쓰레드 창에 넣을 대화. 열면 마지막 답글까지 읽은 것으로 한다."""
    post, edoc = await visible_edoc(session, authz, post_id)
    if await new_reply_counts(session, [post_id], authz.user.id):
        await mark_read(session, authz.user.id, post_id)
        await publish_counts(session, [authz.user.id])
        await session.commit()
    access = await authz.edoc_access(post_id)
    author = await session.get(User, post.author_id)
    return fragment(
        "partials/edoc_thread.html",
        post=post,
        edoc=edoc,
        statuses=EDOC_STATUSES,
        author_name=author.name if author else "",
        replies=await suggestions.replies(session, post, set()),
        acks=await reply_acks(session, post_id),
        can_reply=access.reply_write,
        me=authz.user.id,
    )


async def open_thread(session, authz, post_id: int) -> Post:
    """결재와 답글이 겹쳐도 끝난 뒤에 답글이 남지 않도록 문서 행을 잡고 본다."""
    post, _ = await visible_edoc(session, authz, post_id)
    edoc = await engine.lock_edoc(session, post_id)
    if not await edoc_is_open(session, edoc):
        raise HTTPException(status.HTTP_409_CONFLICT, "끝난 문서의 대화는 읽기만 됩니다.")
    if not (await authz.edoc_access(post_id)).reply_write:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "참여자만 글을 쓸 수 있습니다.")
    return post


async def reply_fragment(session, authz, post: Post, reply_id: int) -> HTMLResponse:
    views = await suggestions.replies(session, post, set())
    view = next(item for item in views if item.post.id == reply_id)
    return fragment(
        "partials/edoc_reply.html",
        post=post,
        r=view,
        acks=await reply_acks(session, post.id),
        can_reply=(await authz.edoc_access(post.id)).reply_write,
        me=authz.user.id,
    )


@dataclass
class ReplyAcks:
    """답글에서 멘션한 사람들의 읽음 확인."""

    total: int = 0
    pending: list[str] = field(default_factory=list)
    waiting_ids: set[int] = field(default_factory=set)


async def reply_acks(session, post_id: int) -> dict[int, ReplyAcks]:
    rows = await session.execute(
        select(MentionAck.post_id, User.id, User.name, MentionAck.acked_at)
        .join(User, User.id == MentionAck.user_id)
        .join(Post, Post.id == MentionAck.post_id)
        .where(Post.parent_post_id == post_id)
        .order_by(User.name)
    )
    found: dict[int, ReplyAcks] = {}
    for reply_id, user_id, name, acked_at in rows:
        acks = found.setdefault(reply_id, ReplyAcks())
        acks.total += 1
        if acked_at is None:
            acks.pending.append(name)
            acks.waiting_ids.add(user_id)
    return found


@router.get("/edoc/{post_id}/mention-candidates")
async def mention_candidates(
    post_id: int, session: SessionDep, authz: AuthzDep, q: Search = ""
) -> list[dict[str, object]]:
    """@ 자동완성. 이 문서를 볼 수 있는 참여자만 나온다."""
    await visible_edoc(session, authz, post_id)
    if not (await authz.edoc_access(post_id)).reply_write:
        raise not_found()
    ids = await edoc_participants(session, post_id) - {authz.user.id}
    users = list(
        await session.scalars(
            select(User)
            .where(
                User.id.in_(ids), User.status == "active", User.name.contains(q, autoescape=True)
            )
            .order_by(User.name, User.id)
            .limit(MENTION_CANDIDATES)
        )
    )
    # 같은 이름의 사용자나 소속이 또 있으면 번호를 붙여 구분한다(mentions.find_mentions).
    names = [row.name for row in users]
    same = list(
        await session.scalars(
            select(User.name).where(User.status == "active", User.name.in_(names))
        )
    )
    same += await session.scalars(select(Department.name).where(Department.name.in_(names)))
    return [
        {
            "label": row.name,
            "detail": row.email,
            "insert": f"{row.name}#{row.id}" if same.count(row.name) > 1 else row.name,
            "disabled": False,
        }
        for row in users
    ]


@router.post("/edoc/replies/{reply_id}/ack", response_class=HTMLResponse)
async def acknowledge(reply_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    """멘션의 읽음 확인. 끝난 문서의 답글도 확인할 수 있다."""
    found = await session.get(Post, reply_id)
    if found is None or found.parent_post_id is None or found.deleted_at is not None:
        raise not_found()
    post, _ = await visible_edoc(session, authz, found.parent_post_id)
    if await session.get(MentionAck, (found.id, authz.user.id)) is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "읽음 확인 대상이 아닙니다.")
    acked = await session.scalar(
        update(MentionAck)
        .where(
            MentionAck.post_id == found.id,
            MentionAck.user_id == authz.user.id,
            MentionAck.acked_at.is_(None),
        )
        .values(acked_at=datetime.now(UTC))
        .returning(MentionAck.user_id)
    )
    if acked is not None:
        record_audit(
            session,
            actor_id=authz.user.id,
            action="mention.ack",
            target_type="post",
            target_id=found.id,
            channel_id=found.channel_id,
        )
        await handoff.announce(session, post.id, [authz.user.id])
    await session.commit()
    return await reply_fragment(session, authz, post, found.id)


@router.post(
    "/edoc/{post_id}/replies",
    response_class=HTMLResponse,
    dependencies=[Depends(check_upload_size)],
)
async def reply(
    post_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
    files: Files = None,
) -> HTMLResponse:
    files = files or []
    post = await open_thread(session, authz, post_id)
    require_content(body, files)
    created = Post(
        channel_id=post.channel_id, parent_post_id=post.id, author_id=authz.user.id, body_md=body
    )
    session.add(created)
    await session.flush()
    await apply_mentions(session, created, post, await session.get(Channel, post.channel_id))
    await store_attachments(session, created, files)
    # 내가 쓰면서 앞의 답글도 본 것으로 한다.
    await mark_read(session, authz.user.id, post.id)
    await handoff.announce(session, post.id)
    await session.commit()
    return await reply_fragment(session, authz, post, created.id)


async def own_reply(session, authz, reply_id: int) -> tuple[Post, Post]:
    found = await session.get(Post, reply_id, with_for_update=True)
    if found is None or found.parent_post_id is None or found.deleted_at is not None:
        raise not_found()
    channel = await session.get(Channel, found.channel_id)
    if channel.type != "edoc":
        raise not_found()
    post = await open_thread(session, authz, found.parent_post_id)
    if found.author_id != authz.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "본인 답글만 고칠 수 있습니다.")
    return post, found


@router.post("/edoc/replies/{reply_id}/edit", response_class=HTMLResponse)
async def edit_reply(
    reply_id: int,
    session: SessionDep,
    authz: AuthzDep,
    body: Annotated[str, Form(max_length=MAX_BODY_LENGTH)] = "",
) -> HTMLResponse:
    post, found = await own_reply(session, authz, reply_id)
    if not body.strip() and not await engine.attachments(session, found.id):
        raise bad("내용을 입력해 주세요.")
    if body != found.body_md:
        await save_revision(session, found, authz.user.id)
        found.body_md = body
        found.edited_at = datetime.now(UTC)
        await apply_mentions(session, found, post, await session.get(Channel, post.channel_id))
        await handoff.announce(session, post.id)
    await session.commit()
    return await reply_fragment(session, authz, post, found.id)


@router.post("/edoc/replies/{reply_id}/delete", response_class=HTMLResponse)
async def delete_reply(reply_id: int, session: SessionDep, authz: AuthzDep) -> HTMLResponse:
    post, found = await own_reply(session, authz, reply_id)
    found.deleted_at = datetime.now(UTC)
    found.deleted_by = authz.user.id
    record_audit(
        session,
        actor_id=authz.user.id,
        action="post.delete",
        target_type="post",
        target_id=found.id,
        channel_id=found.channel_id,
    )
    pending = await session.scalars(
        select(MentionAck.user_id).where(
            MentionAck.post_id == found.id, MentionAck.acked_at.is_(None)
        )
    )
    await handoff.announce(session, post.id, list(pending))
    await session.commit()
    return HTMLResponse("")
