"""전자결재(edoc_channel.md) 1단계.

부서장, 양식, 기안, 결재선, 결재·합의·반려·회수, 볼 수 있는 사람, 결재 채널 사용 중지.
"""

import asyncio
import html
import io
import json
import re
from datetime import UTC, datetime

import pytest
from openpyxl import Workbook
from sqlalchemy import select, update

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.models import (
    Attachment,
    AuditLog,
    Department,
    DepartmentReceiver,
    Edoc,
    EdocForm,
    EdocFormVersion,
    EdocHandoff,
    EdocManager,
    EdocReference,
    EdocStep,
    Post,
    User,
)
from app.services import edoc_rules as rules
from app.services.delivery import count_state
from app.services.edoc_rules import EdocError, LineStep
from tests.conftest import (
    _add,
    add_channel,
    add_department,
    add_group,
    add_user,
    admin_browser,
    browser,
    grant,
    join,
    run,
)

HEAD = {"key": "s1", "kind": "approve", "assign": "drafter_head", "label": "부서장"}
TEXT = {"key": "f1", "kind": "text", "label": "내용", "required": True, "help": ""}


def agree_step(key="s2", **extra) -> dict:
    return {
        "key": key,
        "kind": "agree",
        "assign": "pick",
        "label": "합의",
        "scope": "all",
        "people": [],
        "optional": True,
        **extra,
    }


def pick_step(key="s1", **extra) -> dict:
    return {**agree_step(key), "kind": "approve", "label": "결재", "optional": False, **extra}


def definition(**fields) -> dict:
    return {
        **rules.empty_definition("품의서", "PR"),
        "fields": [TEXT],
        "steps": [HEAD],
        **fields,
    }


def add_form(**fields) -> EdocForm:
    data = definition(**fields)
    form = EdocForm(name=data["name"], code=data["code"])
    run(_add(form))
    publish_form(form, data, 1)
    return form


def publish_form(form: EdocForm, data: dict, number: int) -> None:
    run(
        _add(
            EdocFormVersion(
                form_id=form.id, version=number, definition=data, published_at=datetime.now(UTC)
            )
        )
    )


def rows_of(query) -> list:
    async def load():
        async with SessionLocal() as session:
            return list(await session.scalars(query))

    return run(load())


def one_of(query):
    return rows_of(query)[0]


def change(statement) -> None:
    async def save():
        async with SessionLocal() as session:
            await session.execute(statement)
            await session.commit()

    run(save())


def set_head(department, user) -> None:
    change(
        update(Department)
        .where(Department.id == department.id)
        .values(head_id=user.id if user else None)
    )


def deactivate(user) -> None:
    change(update(User).where(User.id == user.id).values(status="inactive"))


def edoc(post_id: int) -> Edoc:
    return one_of(select(Edoc).where(Edoc.post_id == post_id))


def steps(post_id: int) -> list[EdocStep]:
    return rows_of(
        select(EdocStep).where(EdocStep.post_id == post_id).order_by(EdocStep.step_no, EdocStep.id)
    )


def draft(author, form, *, action="submit", url=None, files=(), line=None, **fields):
    version = rows_of(
        select(EdocFormVersion.id)
        .where(EdocFormVersion.form_id == form.id, EdocFormVersion.version.is_not(None))
        .order_by(EdocFormVersion.version.desc())
    )[0]
    data = {"title": "노트북 구매", "v_f1": "두 대", "version_id": version, "action": action}
    if line is not None:
        data["line"] = json.dumps(line)
    return author.post(
        url or f"/edoc/new/{form.id}",
        data={**data, **fields},
        files=[(key, (name, io.BytesIO(body))) for key, name, body in files] or None,
    )


def submitted(author, form, **fields) -> int:
    response = draft(author, form, **fields)
    assert response.status_code == 200, response.text
    return int(re.fullmatch(r"/edoc/(\d+)", response.headers["HX-Redirect"]).group(1))


def saved(author, form, **fields) -> int:
    response = draft(author, form, action="draft", **fields)
    assert response.status_code == 200, response.text
    return max(rows_of(select(Edoc.post_id)))


def planner(who, form) -> list[dict]:
    """기안 화면이 편집기에 넘긴 결재선."""
    page = who.get(f"/edoc/new/{form.id}").text
    return json.loads(html.unescape(re.search(r"data-steps='([^']*)'", page).group(1)))


def act(who, post_id: int, action="approve", comment="", step_no=None):
    step_no = edoc(post_id).current_step if step_no is None else step_no
    return who.post(
        f"/edoc/{post_id}/act", data={"action": action, "step_no": step_no, "comment": comment}
    )


def ok(response) -> None:
    assert response.status_code == 200, response.text


class Office:
    """개발팀(부서장 박)에 김이 있고, 본사(부서장 최)가 그 위에 있다."""

    def __init__(self) -> None:
        self.admin = add_user("admin")
        self.kim, self.park, self.choi = add_user("김"), add_user("박"), add_user("최")
        self.lee, self.outsider = add_user("이"), add_user("외부")
        self.hq = add_department("본사")
        self.team = add_department("개발팀", self.hq)
        for user in (self.kim, self.park):
            join(user, self.team)
        join(self.choi, self.hq)
        set_head(self.team, self.park)
        set_head(self.hq, self.choi)


@pytest.fixture
def office() -> Office:
    return Office()


# 규칙 ------------------------------------------------------------------------------------------


def test_arrange_keeps_last_approval_and_drops_agreer() -> None:
    line = [
        LineStep("approve", [1]),
        LineStep("agree", [2, 3]),
        LineStep("approve", [2]),
        LineStep("approve", [1]),
    ]
    assert rules.arrange(line) == [
        LineStep("agree", [3]),
        LineStep("approve", [2]),
        LineStep("approve", [1]),
    ]


def test_clean_line_rejects_missing_and_reordered_steps() -> None:
    data = definition(steps=[HEAD, agree_step()], allow_extra=True)
    good = [{"key": "s1"}, {"kind": "approve", "people": [5]}, {"key": "s2", "people": [6]}]
    assert rules.clean_line(good, data)[1] == {"kind": "approve", "people": [5]}
    for bad in ([{"key": "s2"}], [{"key": "s2"}, {"key": "s1"}], [{"key": "s9"}], "x", [1]):
        with pytest.raises(EdocError):
            rules.clean_line(bad, data)
    with pytest.raises(EdocError):
        rules.clean_line(good, {**data, "allow_extra": False})


def test_clean_definition_gives_new_key_when_kind_changes() -> None:
    old = definition()
    raw = definition(fields=[{**TEXT, "kind": "money"}])
    assert rules.clean_definition(raw, [old])["fields"][0]["key"] == "f2"
    assert rules.clean_definition(definition(), [old])["fields"][0]["key"] == "f1"


@pytest.mark.parametrize(
    "fields",
    [
        {"name": ""},
        {"code": "P-1"},
        {"visibility": "x"},
        {"retention_years": "열"},
        {"fields": [{"kind": "x", "label": "a"}]},
        {"steps": [{"kind": "approve", "assign": "x"}]},
        {"fields": [{**TEXT, "key": f"f{n}"} for n in range(31)]},
    ],
)
def test_clean_definition_rejects_bad_settings(fields) -> None:
    with pytest.raises(EdocError):
        rules.clean_definition(definition(**fields), [])


# 부서장 ----------------------------------------------------------------------------------------


def test_head_must_be_team_member_and_survives_user_save(office) -> None:
    admin = admin_browser(office.admin)
    url = f"/admin/departments/{office.team.id}/roles"
    assert admin.post(url, data={"head_id": office.choi.id}).status_code == 400
    ok(admin.post(url, data={"head_id": office.kim.id, "receiver_ids": [office.park.id]}))
    receiver = one_of(select(DepartmentReceiver))
    assert (receiver.department_id, receiver.user_id) == (office.team.id, office.park.id)
    assert browser(office.kim).post(url, data={"head_id": ""}).status_code == 403
    assert "부서장" in admin.get("/admin/org").text


def test_org_excel_sets_head_and_keeps_it(office) -> None:
    admin = admin_browser(office.admin)

    def upload(header, *rows):
        book = Workbook()
        sheet = book.active
        sheet.title = "소속"
        for row in (header, *rows):
            sheet.append(row)
        body = io.BytesIO()
        book.save(body)
        files = {"file": ("a.xlsx", body.getvalue(), "application/octet-stream")}
        return admin.post("/admin/org/import", files=files, data={"mode": "apply"})

    def head() -> int | None:
        return one_of(select(Department).where(Department.id == office.team.id)).head_id

    page = admin.get("/admin/org/export.xlsx")
    assert page.status_code == 200
    upload(["소속"], ["본사 > 개발팀"])
    assert head() == office.park.id
    upload(["소속", "부서장"], ["본사 > 개발팀", office.kim.email])
    assert head() == office.kim.id
    upload(["소속", "부서장"], ["본사 > 개발팀", ""])
    assert head() == office.kim.id
    upload(["소속", "부서장"], ["본사 > 개발팀", office.lee.email])
    assert head() == office.kim.id


# 양식 ------------------------------------------------------------------------------------------


def test_only_managers_open_form_pages(office) -> None:
    kim = browser(office.kim)
    for url in ("/admin/edoc-forms", "/admin/edoc-forms/people?q=김"):
        assert kim.get(url).status_code == 403
    assert kim.post("/admin/edoc-forms", data={"name": "a", "code": "A"}).status_code == 403
    assert kim.get("/admin/edoc-managers").status_code == 403
    ok(admin_browser(office.admin).post("/admin/edoc-managers", data={"people": [office.kim.id]}))
    assert kim.get("/admin/edoc-forms").status_code == 200
    assert kim.get("/admin/edoc-managers").status_code == 403
    assert "결재 양식" in kim.get("/more").text
    admin = admin_browser(office.admin)
    assert "김" in admin.get("/admin/edoc-managers").text
    ok(admin.post(f"/admin/edoc-managers/{office.kim.id}/delete"))
    assert kim.get("/admin/edoc-forms").status_code == 403
    assert not rows_of(select(EdocManager))


def test_form_is_created_published_and_used(office) -> None:
    admin, kim = admin_browser(office.admin), browser(office.kim)
    url = admin.post("/admin/edoc-forms", data={"name": "구매", "code": "pr"}).headers[
        "HX-Redirect"
    ]
    assert "구매" not in kim.get("/edoc/new").text
    assert admin.post("/admin/edoc-forms", data={"name": "b", "code": "PR"}).status_code == 400
    every = [
        {"kind": kind, "label": label, "required": False, "options": ["가", "나"]}
        for kind, label in rules.FIELD_KINDS.items()
    ]
    every[-1]["columns"] = [
        {"kind": kind, "label": label, "options": ["가"]}
        for kind, label in rules.COLUMN_KINDS.items()
    ]
    raw = definition(name="구매", fields=every, steps=[HEAD, agree_step()], allow_extra=True)
    ok(admin.post(f"{url}/draft", data={"data": json.dumps(raw)}))
    assert "구매" not in kim.get("/edoc/new").text
    assert admin.get(url).status_code == 200
    assert "합의" in admin.get(f"{url}/preview").text
    ok(admin.post(f"{url}/publish", data={"data": json.dumps(raw)}))
    assert "구매" in kim.get("/edoc/new").text
    form = one_of(select(EdocForm))
    page = kim.get(f"/edoc/new/{form.id}")
    assert page.status_code == 200
    for label in rules.FIELD_KINDS.values():
        assert label in page.text
    assert planner(kim, form)[0]["people"][0]["name"] == "박"
    assert admin.post(f"{url}/delete").status_code == 400
    ok(admin.post(f"{url}/active", data={"active": "false"}))
    assert kim.get(f"/edoc/new/{form.id}").status_code == 404
    assert draft(kim, form, v_f1="").status_code == 404
    actions = {row.action for row in rows_of(select(AuditLog))}
    assert {"edoc.form_publish", "edoc.form_active"} <= actions


@pytest.mark.parametrize(
    "fields",
    [
        {"steps": []},
        {"self_complete": True},
        {"steps": [{"kind": "approve", "assign": "user", "people": []}]},
        {"steps": [{"kind": "approve", "assign": "dept_head"}]},
        {"fields": [{"kind": "select", "label": "a"}]},
        {"fields": [{"kind": "table", "label": "a"}]},
        {"references": [9999]},
    ],
)
def test_publish_checks(office, fields) -> None:
    admin = admin_browser(office.admin)
    url = admin.post("/admin/edoc-forms", data={"name": "a", "code": "A"}).headers["HX-Redirect"]
    data = {"data": json.dumps(definition(**fields))}
    ok(admin.post(f"{url}/draft", data=data))
    assert admin.post(f"{url}/publish", data=data).status_code == 400
    ok(admin.post(f"{url}/delete"))


def test_publish_needs_head_of_fixed_department(office) -> None:
    admin = admin_browser(office.admin)
    set_head(office.team, None)
    set_head(office.hq, None)
    url = admin.post("/admin/edoc-forms", data={"name": "a", "code": "A"}).headers["HX-Redirect"]
    step = {"kind": "approve", "assign": "dept_head", "department_id": office.team.id}
    data = {"data": json.dumps(definition(steps=[step]))}
    assert "부서장이 없습니다" in admin.post(f"{url}/publish", data=data).text
    set_head(office.hq, office.choi)
    ok(admin.post(f"{url}/publish", data=data))


def test_samples_load_once_and_publish(office) -> None:
    admin = admin_browser(office.admin)
    ok(admin.post("/admin/edoc-forms/samples"))
    assert admin.post("/admin/edoc-forms/samples").status_code == 409
    for form in rows_of(select(EdocForm)):
        version = one_of(select(EdocFormVersion).where(EdocFormVersion.form_id == form.id))
        url, data = f"/admin/edoc-forms/{form.id}/publish", version.definition
        if data["handoff"]:
            # 접수 부서를 맞춰야 발행된다.
            assert admin.post(url, data={"data": json.dumps(data)}).status_code == 400
            data["handoff"]["departments"] = [office.team.id]
        ok(admin.post(url, data={"data": json.dumps(data)}))


def test_form_is_limited_to_departments(office) -> None:
    other = add_department("영업팀")
    form = add_form(departments=[other.id])
    kim = browser(office.kim)
    assert kim.get(f"/edoc/new/{form.id}").status_code == 403
    assert draft(kim, form).status_code == 403
    below = add_form(code="B", departments=[office.hq.id])
    assert kim.get(f"/edoc/new/{below.id}").status_code == 200


# 기안과 결재 -----------------------------------------------------------------------------------


def test_submit_approve_and_close(office) -> None:
    form = add_form(steps=[HEAD, pick_step("s2")], references=[office.lee.id])
    kim, park, choi = browser(office.kim), browser(office.park), browser(office.choi)
    post_id = submitted(
        kim,
        form,
        line=[{"key": "s1"}, {"key": "s2", "people": [office.choi.id]}],
        files=[("files", "견적.pdf", b"%PDF")],
    )
    row = edoc(post_id)
    assert row.number == f"PR-{datetime.now().year}-0001"
    assert [step.user_id for step in steps(post_id)] == [office.park.id, office.choi.id]
    assert "노트북 구매" in park.get("/edoc").text
    assert "노트북 구매" in park.get("/todo").text
    assert "노트북 구매" not in choi.get("/edoc").text
    assert act(choi, post_id).status_code == 409
    assert "견적.pdf" in choi.get(f"/edoc/{post_id}").text
    ok(act(park, post_id, comment="좋습니다"))
    assert act(park, post_id, step_no=1).status_code == 409
    assert "좋습니다" in choi.get(f"/edoc/{post_id}").text
    assert "노트북 구매" in choi.get("/edoc").text
    ok(act(choi, post_id))
    row = edoc(post_id)
    assert row.status == "approved"
    assert row.retain_until.year == row.closed_at.year + 5
    assert "결재 결과" in kim.get("/todo").text
    kim.get(f"/edoc/{post_id}")
    assert "결재 결과" not in kim.get("/todo").text
    for box, who in (("mine", kim), ("done", park), ("reference", browser(office.lee))):
        assert "노트북 구매" in who.get(f"/edoc?box={box}").text
    assert "노트북 구매" in kim.get("/edoc?box=mine&q=두 대").text
    assert "노트북 구매" not in kim.get("/edoc?box=mine&q=없는말").text
    actions = [log.action for log in rows_of(select(AuditLog).order_by(AuditLog.id))]
    assert [one for one in actions if one.startswith("edoc.")] == [
        "edoc.submit",
        "edoc.approve",
        "edoc.approve",
    ]
    page = admin_browser(office.admin).get("/admin/audit").text
    assert row.number in page and "노트북 구매" not in page


def test_agree_waits_for_everyone_and_one_reject_closes(office) -> None:
    form = add_form(steps=[agree_step(), HEAD], code="A")
    kim, lee, out = browser(office.kim), browser(office.lee), browser(office.outsider)
    line = [{"key": "s2", "people": [office.lee.id, office.outsider.id]}, {"key": "s1"}]
    post_id = submitted(kim, form, line=line)
    ok(act(lee, post_id))
    assert edoc(post_id).current_step == 1
    assert act(browser(office.park), post_id).status_code == 409
    ok(act(out, post_id))
    assert edoc(post_id).current_step == 2
    second = submitted(kim, form, line=line)
    assert act(lee, second, "reject").status_code == 400
    ok(act(lee, second, "reject", "예산 초과"))
    assert edoc(second).status == "rejected"
    assert act(out, second).status_code == 409
    assert "예산 초과" in kim.get(f"/edoc/{second}").text
    assert edoc(second).number.endswith("-0002")


def test_withdraw_only_before_first_approval(office) -> None:
    form = add_form(steps=[agree_step(optional=False), HEAD])
    kim, lee = browser(office.kim), browser(office.lee)
    line = [{"key": "s2", "people": [office.lee.id, office.choi.id]}, {"key": "s1"}]
    first = submitted(kim, form, line=line)
    assert lee.post(f"/edoc/{first}/withdraw").status_code == 409
    ok(kim.post(f"/edoc/{first}/withdraw"))
    assert edoc(first).status == "withdrawn"
    assert act(lee, first).status_code == 409
    second = submitted(kim, form, line=line)
    ok(act(lee, second))
    assert kim.post(f"/edoc/{second}/withdraw").status_code == 409
    assert edoc(second).number.endswith("-0002")


def test_concurrent_withdraw_and_approve(office) -> None:
    from app.services import edoc as engine

    form = add_form()
    post_id = submitted(browser(office.kim), form)

    async def attempt(work):
        async with SessionLocal() as session:
            try:
                await work(session, await engine.lock_edoc(session, post_id))
                await session.commit()
            except EdocError:
                return False
            return True

    async def race():
        return await asyncio.gather(
            attempt(lambda s, e: engine.withdraw(s, e, office.kim.id)),
            attempt(lambda s, e: engine.act(s, e, office.park.id, "approve", 1, "")),
        )

    assert sorted(run(race())) == [False, True]


def test_drafter_head_goes_up_and_top_head_is_skipped(office) -> None:
    form = add_form(steps=[HEAD, pick_step("s2", optional=True)])
    post_id = submitted(browser(office.park), form)
    assert [step.user_id for step in steps(post_id)] == [office.choi.id]
    choi = browser(office.choi)
    response = draft(choi, form)
    assert response.status_code == 400 and "결재할 사람이 없습니다" in response.text
    top = submitted(choi, form, line=[{"key": "s1"}, {"key": "s2", "people": [office.lee.id]}])
    assert [step.user_id for step in steps(top)] == [office.lee.id]


def test_missing_head_blocks_submit_with_reason(office) -> None:
    form = add_form()
    set_head(office.team, None)
    set_head(office.hq, None)
    kim = browser(office.kim)
    assert "부서장이 정해지지 않았습니다" in planner(kim, form)[0]["error"]
    response = draft(kim, form)
    assert response.status_code == 400 and "부서장이 정해지지" in response.text
    ok(draft(kim, form, action="draft"))
    nobody = browser(office.outsider)
    assert "소속이 없어" in draft(nobody, form).text


def test_upper_and_fixed_heads(office) -> None:
    upper = {"key": "s1", "kind": "approve", "assign": "upper_head", "label": "상위"}
    fixed = {
        "key": "s2",
        "kind": "approve",
        "assign": "dept_head",
        "label": "본부",
        "department_id": office.team.id,
    }
    form = add_form(steps=[fixed, upper])
    post_id = submitted(browser(office.kim), form)
    assert [step.user_id for step in steps(post_id)] == [office.park.id, office.choi.id]


@pytest.mark.parametrize("case", ["missing", "order", "scope", "list", "self", "inactive", "extra"])
def test_tampered_line_is_blocked(office, case) -> None:
    form = add_form(
        steps=[
            HEAD,
            agree_step(scope="department"),
            pick_step("s3", scope="list", people=[office.choi.id]),
        ]
    )
    if case == "inactive":
        deactivate(office.choi)
    picked = {"key": "s3", "people": [office.choi.id]}
    line = {
        "missing": [{"key": "s2"}, picked],
        "order": [{"key": "s2"}, {"key": "s1"}, picked],
        "scope": [{"key": "s1"}, {"key": "s2", "people": [office.lee.id]}, picked],
        "list": [{"key": "s1"}, {"key": "s2"}, {"key": "s3", "people": [office.lee.id]}],
        "self": [{"key": "s1"}, {"key": "s2", "people": [office.kim.id]}, picked],
        "inactive": [{"key": "s1"}, {"key": "s2"}, picked],
        "extra": [{"key": "s1"}, {"key": "s2"}, picked, {"kind": "agree", "people": [1]}],
    }[case]
    assert draft(browser(office.kim), form, line=line).status_code == 400
    assert not rows_of(select(Edoc))


def test_fixed_people_in_request_are_ignored(office) -> None:
    form = add_form()
    post_id = submitted(browser(office.kim), form, line=[{"key": "s1", "people": [office.lee.id]}])
    assert [step.user_id for step in steps(post_id)] == [office.park.id]


def test_extra_steps_go_between_fixed_steps(office) -> None:
    form = add_form(steps=[HEAD, pick_step("s2")], allow_extra=True)
    line = [
        {"key": "s1"},
        {"kind": "agree", "people": [office.lee.id, office.outsider.id]},
        {"key": "s2", "people": [office.choi.id]},
    ]
    post_id = submitted(browser(office.kim), form, line=line)
    assert [(step.step_no, step.kind) for step in steps(post_id)] == [
        (1, "approve"),
        (2, "agree"),
        (2, "agree"),
        (3, "approve"),
    ]


def test_self_complete_form_is_approved_at_once(office) -> None:
    form = add_form(steps=[], self_complete=True)
    kim = browser(office.kim)
    post_id = submitted(kim, form)
    assert edoc(post_id).status == "approved"
    assert "결재 결과" not in kim.get("/todo").text


def test_line_preview_follows_department(office) -> None:
    sales, boss = add_department("영업팀"), add_user("영업장")
    join(office.kim, sales)
    join(boss, sales)
    set_head(sales, boss)
    form = add_form()
    kim = browser(office.kim)
    assert "data-edoc-department" in kim.get(f"/edoc/new/{form.id}").text
    url = f"/edoc/forms/{form.id}/line?department_id="
    assert kim.get(url + str(sales.id)).json()[0]["people"][0]["name"] == "영업장"
    assert kim.get(url + str(office.hq.id)).status_code == 400
    post_id = submitted(kim, form, department_id=sales.id)
    assert steps(post_id)[0].user_id == boss.id
    assert draft(kim, form, department_id=office.hq.id).status_code == 400


# 입력 값 ---------------------------------------------------------------------------------------


def test_required_fields_and_files_block_submit_only(office) -> None:
    proof = {"key": "f2", "kind": "file", "label": "견적서", "required": True, "help": ""}
    form = add_form(fields=[TEXT, proof])
    kim = browser(office.kim)
    assert draft(kim, form).status_code == 400
    assert draft(kim, form, v_f1="", files=[("v_f2", "a.pdf", b"x")]).status_code == 400
    post_id = saved(kim, form, v_f1="", files=[("v_f2", "a.pdf", b"x"), ("files", "b.pdf", b"y")])
    proof_id, loose_id = (row.id for row in rows_of(select(Attachment).order_by(Attachment.id)))
    page = kim.get(f"/edoc/{post_id}/edit").text
    assert "a.pdf" in page and "b.pdf" in page
    # 증빙의 체크를 빼면 필수 검사에 걸린다. 다른 첨부를 증빙이라고 보내도 받지 않는다.
    url = f"/edoc/{post_id}/edit"
    assert draft(kim, form, url=url).status_code == 400
    assert draft(kim, form, url=url, k_f2=loose_id).status_code == 400
    ok(draft(kim, form, url=url, k_f2=proof_id))
    assert edoc(post_id).status == "in_progress"
    page = browser(office.park).get(f"/edoc/{post_id}").text
    assert "a.pdf" in page and "b.pdf" not in page
    assert browser(office.park).get(f"/attachments/{proof_id}").status_code == 200
    assert browser(office.park).get(f"/attachments/{loose_id}").status_code == 404
    assert draft(kim, form, url=url, k_f2=proof_id).status_code == 409


def test_values_are_shown_and_checked(office) -> None:
    def item(number, kind, **extra):
        return {
            "key": f"f{number}",
            "kind": kind,
            "label": f"{kind}칸",
            "required": False,
            "help": "",
            **extra,
        }

    form = add_form(
        fields=[
            TEXT,
            item(2, "money"),
            item(3, "period"),
            item(4, "department"),
            item(5, "person", scope="listed", department_id=office.hq.id, multiple=False),
            item(6, "table", columns=[item(7, "text"), item(8, "money")]),
        ]
    )
    kim = browser(office.kim)
    table = json.dumps([{"f7": "노트북", "f8": "1,500,000"}, {"f7": "마우스", "f8": "20000"}, {}])
    post_id = submitted(
        kim,
        form,
        v_f2="1,520,000",
        v_f3=["2026-12-01", "2026-12-31"],
        v_f4=office.hq.id,
        v_f5=office.choi.id,
        v_f6=table,
    )
    page = kim.get(f"/edoc/{post_id}").text
    for text in ("1,520,000원", "2026-12-01 ~ 2026-12-31", "본사", "최", "마우스", "합계"):
        assert text in page
    assert "마우스" in one_of(select(Post).where(Post.id == post_id)).body_md
    for bad in (
        {"v_f2": "1.5"},
        {"v_f2": "백"},
        {"v_f3": ["2026-12-31", "2026-12-01"]},
        {"v_f3": ["2026-12-31", ""]},
        {"v_f4": "999"},
        {"v_f5": str(office.lee.id)},
        {"v_f6": "{"},
        {"v_f6": json.dumps([{"f8": "열"}])},
        {"title": " "},
    ):
        assert draft(kim, form, **bad).status_code == 400, bad


# 임시저장과 다시 기안 --------------------------------------------------------------------------


def test_draft_is_private_and_deletable(office) -> None:
    form = add_form(references=[office.lee.id])
    kim, park = browser(office.kim), browser(office.park)
    post_id = saved(kim, form)
    assert "노트북 구매" in kim.get("/edoc?box=draft").text
    for who in (park, browser(office.lee), admin_browser(office.admin)):
        assert who.get(f"/edoc/{post_id}").status_code == 404
        assert who.post(f"/edoc/{post_id}/delete").status_code == 404
    ok(kim.post(f"/edoc/{post_id}/delete"))
    assert kim.get(f"/edoc/{post_id}").status_code == 404
    assert "노트북 구매" not in kim.get("/edoc?box=draft").text


def test_republish_keeps_running_document_and_moves_draft(office) -> None:
    form = add_form()
    kim = browser(office.kim)
    running, waiting = submitted(kim, form), saved(kim, form)
    old = rows_of(select(EdocFormVersion.id))[0]
    new_field = {**TEXT, "key": "f2", "label": "새 항목", "required": False}
    publish_form(form, definition(fields=[new_field], steps=[pick_step("s2")]), 2)
    page = browser(office.park).get(f"/edoc/{running}").text
    assert "두 대" in page and "새 항목" not in page
    ok(act(browser(office.park), running))
    url = f"/edoc/{waiting}/edit"
    page = kim.get(url).text
    assert "새 항목" in page and "사라집니다" in page
    assert draft(kim, form, url=url, version_id=old).status_code == 409
    ok(draft(kim, form, url=url, line=[{"key": "s2", "people": [office.lee.id]}]))
    assert steps(waiting)[0].user_id == office.lee.id


def test_redraft_copies_values_files_and_line(office) -> None:
    proof = {"key": "f2", "kind": "file", "label": "견적서", "required": True, "help": ""}
    form = add_form(fields=[TEXT, proof], steps=[pick_step()])
    kim, lee = browser(office.kim), browser(office.lee)
    line = [{"key": "s1", "people": [office.lee.id]}]
    files = [("v_f2", "a.pdf", b"x"), ("files", "b.pdf", b"y")]
    post_id = submitted(kim, form, line=line, files=files, references=office.choi.id)
    assert kim.post(f"/edoc/{post_id}/redraft").status_code == 409
    ok(act(lee, post_id, "reject", "다시"))
    assert lee.post(f"/edoc/{post_id}/redraft").status_code == 409
    new_id = int(
        re.search(
            r"/edoc/(\d+)/edit", kim.post(f"/edoc/{post_id}/redraft").headers["HX-Redirect"]
        ).group(1)
    )
    new = edoc(new_id)
    assert new.source_post_id == post_id and new.plan["line"] == line
    copied = rows_of(select(Attachment).where(Attachment.post_id == new_id).order_by(Attachment.id))
    assert [row.file_name for row in copied] == ["a.pdf", "b.pdf"]
    assert new.values["f2"] == [copied[0].id]
    ok(
        draft(
            kim,
            form,
            url=f"/edoc/{new_id}/edit",
            k_f2=copied[0].id,
            k_files=copied[1].id,
            line=line,
        )
    )
    assert edoc(post_id).number in kim.get(f"/edoc/{new_id}").text
    assert edoc(post_id).status == "rejected"


# 볼 수 있는 사람 -------------------------------------------------------------------------------


def test_only_participants_see_anything(office) -> None:
    mate = add_user("동료")
    join(mate, office.team)
    form = add_form()
    kim, park = browser(office.kim), browser(office.park)
    post_id = submitted(kim, form, files=[("files", "a.pdf", b"x")])
    run(_add(EdocManager(user_id=mate.id, added_by=office.admin.id)))
    channel = one_of(select(Post).where(Post.id == post_id)).channel_id
    for subject in (office.lee, office.team):
        from app.models import Channel

        grant(
            one_of(select(Channel).where(Channel.id == channel)),
            subject,
            read="allow",
            write="allow",
            reply_read="allow",
            reply_write="allow",
        )
    file_id = one_of(select(Attachment)).id
    ok(park.post(f"/edoc/{post_id}/replies", data={"body": "확인 중"}))
    for who in (browser(mate), browser(office.lee), admin_browser(office.admin)):
        for url in (
            f"/edoc/{post_id}",
            f"/edoc/{post_id}/edit",
            f"/edoc/{post_id}/thread",
            f"/posts/{post_id}",
            f"/posts/{post_id}/thread",
            f"/attachments/{file_id}",
        ):
            assert who.get(url).status_code in (403, 404, 409), url
            assert "노트북" not in who.get(url).text
        for url in (f"/channels/{channel}", "/search?q=노트북", "/todo", "/", "/edoc"):
            assert "노트북 구매" not in who.get(url).text, url
        assert act(who, post_id).status_code == 404
        for url in ("withdraw", "redraft"):
            assert who.post(f"/edoc/{post_id}/{url}").status_code == 404
        data = {"body": "엿보기"}
        assert who.post(f"/edoc/{post_id}/replies", data=data).status_code == 404
    ok(park.get(f"/edoc/{post_id}"))


def test_common_post_paths_are_closed(office) -> None:
    form = add_form()
    kim = browser(office.kim)
    post_id = submitted(kim, form, files=[("files", "a.pdf", b"x")])
    file_id = one_of(select(Attachment)).id
    assert kim.post(f"/attachments/{file_id}/delete").status_code == 409
    assert kim.post(f"/posts/{post_id}/delete").status_code in (403, 409)
    assert kim.post(f"/posts/{post_id}/edit", data={"body": "x"}).status_code in (403, 404, 409)
    assert kim.get(f"/posts/{post_id}").headers["location"] == f"/edoc/{post_id}"


@pytest.mark.parametrize("visibility", ["participants", "department", "all"])
def test_visibility_opens_after_approval_for_reading(office, visibility) -> None:
    mate = add_user("동료")
    join(mate, office.team)
    form = add_form(visibility=visibility)
    post_id = submitted(browser(office.kim), form)
    people = {"mate": browser(mate), "lee": browser(office.lee)}
    for who in people.values():
        assert who.get(f"/edoc/{post_id}").status_code == 404
    ok(act(browser(office.park), post_id))
    seen = {name for name, who in people.items() if who.get(f"/edoc/{post_id}").status_code == 200}
    assert (
        seen == {"participants": set(), "department": {"mate"}, "all": {"mate", "lee"}}[visibility]
    )
    for who in people.values():
        reply = who.post(f"/edoc/{post_id}/replies", data={"body": "a"})
        assert reply.status_code in (404, 409)


def test_thread_closes_with_document(office) -> None:
    form = add_form(references=[office.lee.id])
    kim, park, lee = browser(office.kim), browser(office.park), browser(office.lee)
    post_id = submitted(kim, form)
    response = lee.post(f"/edoc/{post_id}/replies", data={"body": "왜 두 대인가요?"})
    ok(response)
    reply_id = int(re.search(r'id="post-(\d+)"', response.text).group(1))
    assert "왜 두 대인가요?" in kim.get(f"/edoc/{post_id}/thread").text
    url = f"/edoc/replies/{reply_id}"
    assert kim.post(f"{url}/edit", data={"body": "x"}).status_code == 403
    ok(lee.post(f"{url}/edit", data={"body": "몇 대인가요?"}))
    ok(act(park, post_id))
    assert lee.post(f"{url}/delete").status_code == 409
    assert kim.post(f"/edoc/{post_id}/replies", data={"body": "네"}).status_code == 409
    assert "진행 중인 문서에만" in kim.get(f"/edoc/{post_id}/thread").text


# 개수와 알림 -----------------------------------------------------------------------------------


def counts(user) -> int:
    async def load():
        return (await count_state(user.id)).edoc

    return run(load())


def test_counts_follow_turn_result_and_reference(office) -> None:
    form = add_form(references=[office.lee.id])
    kim, park = browser(office.kim), browser(office.park)
    post_id = submitted(kim, form)
    assert [counts(one) for one in (office.kim, office.park, office.lee)] == [0, 1, 1]
    ok(browser(office.lee).get(f"/edoc/{post_id}"))
    assert one_of(select(EdocReference)).read_at is not None
    ok(act(park, post_id))
    assert [counts(one) for one in (office.kim, office.park, office.lee)] == [1, 0, 0]
    kim.get(f"/edoc/{post_id}")
    assert counts(office.kim) == 0


def test_push_is_queued(office, monkeypatch) -> None:
    form = add_form()
    kim, park = browser(office.kim), browser(office.park)
    queued = []

    async def enqueue(session, kind, post_id, people, actor_id, *args, **kwargs):
        queued.append((kind, set(people)))

    monkeypatch.setattr("app.services.notify.enqueue", enqueue)
    post_id = submitted(kim, form)
    ok(act(park, post_id))
    assert [row for row in queued if row[1]] == [
        ("edoc_turn", {office.park.id}),
        ("edoc_result", {office.kim.id}),
    ]


# 멈춘 결재 -------------------------------------------------------------------------------------


def test_manager_replaces_inactive_approver(office) -> None:
    form = add_form(steps=[HEAD, pick_step("s2")])
    kim, admin = browser(office.kim), admin_browser(office.admin)
    post_id = submitted(kim, form, line=[{"key": "s1"}, {"key": "s2", "people": [office.choi.id]}])
    step_id = steps(post_id)[0].id
    url = f"/admin/edoc-steps/{step_id}/replace"
    data = {"new_id": office.lee.id, "reason": "퇴사"}
    assert admin.post(url, data=data).status_code == 409
    deactivate(office.park)
    assert "노트북 구매" in admin.get("/admin/edoc-forms").text
    assert "결재자가 비활성인 문서" in admin.get("/todo").text
    assert kim.post(url, data=data).status_code == 403
    for bad in (
        {**data, "reason": " "},
        {"reason": "a"},
        {**data, "new_id": office.kim.id},
        {**data, "new_id": office.choi.id},
        {**data, "new_id": office.admin.id},
        {**data, "new_id": office.park.id},
    ):
        assert admin.post(url, data=bad).status_code == 400, bad
    ok(admin.post(url, data=data))
    assert admin.get(f"/edoc/{post_id}").status_code == 404
    ok(act(browser(office.lee), post_id))
    assert edoc(post_id).current_step == 2
    log = one_of(select(AuditLog).where(AuditLog.action == "edoc.replace"))
    assert log.detail["reason"] == "퇴사"
    assert "결재자 교체" in admin.get("/admin/audit").text


# 기존 결재 채널 사용 중지 ----------------------------------------------------------------------


def test_closed_approval_channel_leaves_no_todo(office, monkeypatch) -> None:
    group = add_group(office.admin)
    channel = add_channel(group, "옛결재", type="approval")
    for user in (office.kim, office.park):
        grant(channel, user, read="allow", write="allow", reply_read="allow", reply_write="allow")
    page = browser(office.kim).get("/todo").text
    assert "결재 채널에서 처리할 결재" in page
    monkeypatch.setattr(get_settings(), "disabled_channel_types", frozenset({"approval"}))
    page = browser(office.kim).get("/todo").text
    assert "결재 채널에서 처리할 결재" not in page and "결재할 문서" in page
    assert browser(office.kim).get(f"/channels/{channel.id}").status_code in (403, 404)


# 다른 부서에 전달 ------------------------------------------------------------------------------


class Desk(Office):
    """인사팀(부서장 문, 접수자 한·정)이 더 있다."""

    def __init__(self) -> None:
        super().__init__()
        self.hr = add_department("인사팀")
        self.moon, self.han, self.jung = add_user("문"), add_user("한"), add_user("정")
        for user in (self.moon, self.han, self.jung):
            join(user, self.hr)
        set_head(self.hr, self.moon)
        for user in (self.han, self.jung):
            run(_add(DepartmentReceiver(department_id=self.hr.id, user_id=user.id)))

    def form(self, **fields) -> EdocForm:
        setting = {
            "kind": "receive",
            "assign": "fixed",
            "departments": [self.hr.id],
            "pick_person": False,
        }
        return add_form(handoff={**setting, **fields.pop("handoff", {})}, **fields)

    def sent(self, **fields) -> int:
        """승인까지 끝나 인사팀에 도착한 문서."""
        post_id = submitted(browser(self.kim), self.form(**fields))
        ok(act(browser(self.park), post_id))
        return post_id


@pytest.fixture
def desk() -> Desk:
    return Desk()


def handoff(post_id: int) -> EdocHandoff:
    return rows_of(
        select(EdocHandoff).where(EdocHandoff.post_id == post_id).order_by(EdocHandoff.id)
    )[-1]


def move(who, post_id: int, action: str, handoff_id=None, **fields):
    return who.post(
        f"/edoc/{post_id}/handoff",
        data={"action": action, "handoff_id": handoff_id or handoff(post_id).id, **fields},
    )


def test_receiver_accepts_and_finishes(desk) -> None:
    kim, han, jung = browser(desk.kim), browser(desk.han), browser(desk.jung)
    post_id = submitted(kim, desk.form())
    assert han.get(f"/edoc/{post_id}").status_code == 404
    assert not rows_of(select(EdocHandoff))
    ok(act(browser(desk.park), post_id))
    assert handoff(post_id).status == "waiting"
    assert [counts(one) for one in (desk.han, desk.jung, desk.moon, desk.lee)] == [1, 1, 0, 0]
    for who in (han, jung):
        assert "노트북 구매" in who.get("/todo").text
        assert "노트북 구매" in who.get("/edoc?box=receive").text
    assert move(kim, post_id, "accept").status_code == 409
    assert move(han, post_id, "finish").status_code == 409
    ok(move(han, post_id, "accept"))
    assert move(jung, post_id, "accept").status_code == 409
    assert [counts(one) for one in (desk.han, desk.jung)] == [1, 0]
    assert jung.get(f"/edoc/{post_id}").status_code == 200
    assert move(jung, post_id, "finish").status_code == 409
    # 전달이 남아 있는 동안은 대화가 열려 있다.
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": "급합니다"}))
    kim.get(f"/edoc/{post_id}")
    ok(move(han, post_id, "finish", comment="발급했습니다"))
    assert handoff(post_id).status == "done"
    assert counts(desk.kim) == 1
    assert "처리가 끝난 문서" in kim.get("/todo").text
    assert "발급했습니다" in kim.get(f"/edoc/{post_id}").text
    assert counts(desk.kim) == 0
    assert "노트북 구매" in han.get("/edoc?box=done").text
    assert "노트북 구매" not in jung.get("/edoc?box=done").text
    assert kim.post(f"/edoc/{post_id}/replies", data={"body": "네"}).status_code == 409
    actions = {row.action for row in rows_of(select(AuditLog))}
    assert {"edoc.send", "edoc.accept", "edoc.finish"} <= actions
    assert admin_browser(desk.admin).get(f"/edoc/{post_id}").status_code == 404


def test_returned_document_is_resent_or_ended(desk) -> None:
    kim, han = browser(desk.kim), browser(desk.han)
    post_id = desk.sent()
    first = handoff(post_id).id
    assert move(han, post_id, "return").status_code == 400
    ok(move(han, post_id, "return", comment="제출처를 적어 주세요"))
    kim.get(f"/edoc/{post_id}")
    assert counts(desk.kim) == 1
    assert "반송된 문서" in kim.get("/todo").text
    assert "제출처를 적어 주세요" in kim.get(f"/edoc/{post_id}").text
    assert kim.post(f"/edoc/{post_id}/redraft").status_code == 409
    assert move(han, post_id, "resend").status_code == 409
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": "은행입니다"}))
    ok(move(kim, post_id, "resend"))
    assert handoff(post_id).status == "waiting" and handoff(post_id).id != first
    assert move(han, post_id, "accept", handoff_id=first).status_code == 409
    assert counts(desk.kim) == 0
    ok(move(han, post_id, "accept"))
    ok(move(han, post_id, "return", comment="다시"))
    ok(move(kim, post_id, "end"))
    assert handoff(post_id).status == "ended"
    assert counts(desk.kim) == 0
    assert edoc(post_id).status == "approved"
    assert "HX-Redirect" in kim.post(f"/edoc/{post_id}/redraft").headers


def test_transfer_stays_in_department(desk) -> None:
    post_id = desk.sent()
    han, moon, jung = browser(desk.han), browser(desk.moon), browser(desk.jung)
    assert move(han, post_id, "transfer", new_id=desk.jung.id).status_code == 409
    ok(move(han, post_id, "accept"))
    for wrong in (desk.lee, desk.han, desk.kim):
        assert move(han, post_id, "transfer", new_id=wrong.id).status_code == 400
    ok(move(han, post_id, "transfer", new_id=desk.jung.id))
    assert handoff(post_id).assignee_id == desk.jung.id
    assert move(han, post_id, "finish").status_code == 409
    assert han.get(f"/edoc/{post_id}").status_code == 200
    # 부서장은 접수자가 아니어도 문서를 보고 넘길 수 있다.
    assert "노트북 구매" in moon.get("/edoc?box=receive").text
    names = [row["name"] for row in moon.get(f"/edoc/{post_id}/team?q=").json()]
    assert sorted(names) == ["문", "한"]
    ok(move(moon, post_id, "transfer", new_id=desk.moon.id))
    ok(move(moon, post_id, "finish"))
    assert jung.get(f"/edoc/{post_id}/team?q=").status_code == 404


def test_head_assigns_waiting_document(desk) -> None:
    post_id = desk.sent()
    ok(move(browser(desk.moon), post_id, "transfer", new_id=desk.jung.id))
    assert handoff(post_id).status == "processing"
    assert counts(desk.han) == 0 and counts(desk.jung) == 1


def test_drafter_picks_department_and_person(desk) -> None:
    form = desk.form(handoff={"assign": "pick", "departments": [desk.hr.id], "pick_person": True})
    kim = browser(desk.kim)
    page = kim.get(f"/edoc/new/{form.id}").text
    assert "handoff_department" in page and "인사팀" in page
    rows = kim.get(f"/edoc/forms/{form.id}/receivers?department_id={desk.hr.id}").json()
    assert sorted(rows["default"]) == ["정", "한"] and len(rows["team"]) == 3
    url = f"/edoc/forms/{form.id}/receivers?department_id={desk.hq.id}"
    assert kim.get(url).status_code == 400
    for bad in (
        {},
        {"handoff_department": desk.hq.id},
        {"handoff_department": desk.hr.id, "handoff_people": desk.lee.id},
    ):
        assert draft(kim, form, **bad).status_code == 400, bad
    post_id = submitted(kim, form, handoff_department=desk.hr.id, handoff_people=desk.moon.id)
    ok(act(browser(desk.park), post_id))
    assert counts(desk.moon) == 1 and counts(desk.han) == 0
    assert browser(desk.han).get(f"/edoc/{post_id}").status_code == 404


def test_head_receives_without_receivers_and_lost_receiver_returns(desk) -> None:
    from sqlalchemy import delete

    change(delete(DepartmentReceiver))
    form = desk.form()
    kim, park = browser(desk.kim), browser(desk.park)
    post_id = submitted(kim, form)
    ok(act(park, post_id))
    assert counts(desk.moon) == 1
    second = submitted(kim, form)
    set_head(desk.hr, None)
    assert draft(kim, form).status_code == 400
    ok(act(park, second))
    row = handoff(second)
    assert edoc(second).status == "approved"
    assert row.status == "returned" and "접수자나 부서장이 없습니다" in row.comment
    assert move(kim, second, "resend").status_code == 400
    set_head(desk.hr, desk.han)
    ok(move(kim, second, "resend"))
    assert counts(desk.han) >= 1


def test_drafter_takes_back_document_nobody_can_handle(desk) -> None:
    kim = browser(desk.kim)
    post_id = desk.sent()
    ok(move(browser(desk.han), post_id, "accept"))
    assert move(kim, post_id, "end").status_code == 409
    deactivate(desk.han)
    assert move(kim, post_id, "end").status_code == 409
    set_head(desk.hr, None)
    ok(move(kim, post_id, "resend"))
    assert handoff(post_id).status == "waiting" and counts(desk.jung) == 1


def test_self_complete_request_goes_straight_to_receivers(desk) -> None:
    form = desk.form(steps=[], self_complete=True)
    post_id = submitted(browser(desk.kim), form)
    assert edoc(post_id).status == "approved" and counts(desk.han) == 1


def test_purchase_request_sample_goes_to_purchasing(desk) -> None:
    data = next(one for one in rules.samples() if one["name"] == "구매요청서")
    data["handoff"]["departments"] = [desk.hr.id]
    form = add_form(**rules.clean_definition(data, []))
    items = [{"f2": "노트북", "f3": "14인치", "f4": "2", "f5": "1500000", "f6": "3,000,000"}]
    kim = browser(desk.kim)
    fields = {
        "v_f1": json.dumps(items),
        "v_f7": "3,000,000",
        "v_f8": "2026-12-31",
        "v_f9": "신규 입사자 지급",
        "v_f10": "비품비",
    }
    for key in fields:
        assert draft(kim, form, **{**fields, key: ""}).status_code == 400, key
    items[0]["f4"] = "0"
    assert draft(kim, form, **{**fields, "v_f1": json.dumps(items)}).status_code == 400
    post_id = submitted(kim, form, **fields)
    ok(act(browser(desk.park), post_id))
    page = browser(desk.han).get(f"/edoc/{post_id}").text
    assert "14인치" in page and "3,000,000원" in page and "접수" in page


def test_old_form_without_handoff_setting_still_works(desk) -> None:
    form = add_form()
    version = one_of(select(EdocFormVersion))
    data = dict(version.definition)
    data.pop("handoff")
    change(update(EdocFormVersion).values(definition=data))
    post_id = submitted(browser(desk.kim), form)
    ok(act(browser(desk.park), post_id))
    assert not rows_of(select(EdocHandoff))
    admin = admin_browser(desk.admin)
    assert admin.get(f"/admin/edoc-forms/{form.id}").status_code == 200
    assert admin.get(f"/admin/edoc-forms/{form.id}/preview").status_code == 200


@pytest.mark.parametrize(
    "setting",
    [{"kind": "x"}, {"assign": "x"}, {"departments": []}, {"departments": [999]}],
)
def test_handoff_settings_are_checked(desk, setting) -> None:
    admin = admin_browser(desk.admin)
    url = admin.post("/admin/edoc-forms", data={"name": "a", "code": "A"}).headers["HX-Redirect"]
    base = {"kind": "receive", "assign": "fixed", "departments": [desk.hr.id]}
    raw = definition(handoff={**base, **setting})
    assert admin.post(f"{url}/publish", data={"data": json.dumps(raw)}).status_code == 400
    raw["handoff"] = base
    ok(admin.post(f"{url}/publish", data={"data": json.dumps(raw)}))
