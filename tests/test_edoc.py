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
    MentionAck,
    Post,
    PushOutbox,
    User,
)
from app.services import edoc_rules as rules
from app.services import edoc_views
from app.services.delivery import count_state
from app.services.edoc_rules import EdocError, LineStep
from app.services.permissions import Authorizer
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
    # 계산 열은 둘째 열(숫자)에 고정 수를 곱한다.
    every[-1]["columns"] = [
        {"kind": kind, "label": label, "options": ["가"], "left": 1, "constant": "2"}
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


def test_form_shows_title_help_and_guide(office) -> None:
    admin, kim = admin_browser(office.admin), browser(office.kim)
    url = admin.post("/admin/edoc-forms", data={"name": "휴가", "code": "V"}).headers["HX-Redirect"]
    raw = definition(
        title_help="예: 연차 <12/14>", guide="- 3일 전까지\r\n- **진단서** 첨부<script>x</script>"
    )
    ok(admin.post(f"{url}/publish", data={"data": json.dumps(raw)}))
    form = one_of(select(EdocForm))
    for page in (kim.get(f"/edoc/new/{form.id}").text, admin.get(f"{url}/preview").text):
        assert "예: 연차 &lt;12/14&gt;" in page
        assert "<li>3일 전까지</li>" in page and "<strong>진단서</strong>" in page
        assert "<script>x" not in page
    # 문서에는 나오지 않는다.
    # 작성 안내는 기본 정보 탭 안에 있다.
    basic = kim.get(f"/edoc/new/{form.id}").text.split('data-panel="basic"')[1]
    assert "3일 전까지" in basic.split('data-panel="body"')[0]
    key = one_of(select(EdocFormVersion)).definition["fields"][0]["key"]
    post_id = submitted(kim, form, **{f"v_{key}": "내용"})
    assert "3일 전까지" not in kim.get(f"/edoc/{post_id}").text
    for bad in ({"title_help": "가" * 201}, {"guide": "가" * 5001}, {"guide": 1}):
        data = {"data": json.dumps({**raw, **bad})}
        assert admin.post(f"{url}/draft", data=data).status_code == 400
    # 안내가 없는 예전 양식도 그대로 열린다.
    old = definition(code="OLD")
    for key in ("title_help", "guide"):
        old.pop(key)
    legacy = EdocForm(name="예전", code="OLD")
    run(_add(legacy))
    publish_form(legacy, old, 1)
    page = kim.get(f"/edoc/new/{legacy.id}")
    assert page.status_code == 200 and "작성 안내" not in page.text
    assert admin.get(f"/admin/edoc-forms/{legacy.id}").status_code == 200
    assert admin.get(f"/admin/edoc-forms/{legacy.id}/preview").status_code == 200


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
    # 다음 양식이 먼저 발행되어 있어야 하므로 뒤에서부터 발행한다.
    for form in rows_of(select(EdocForm).order_by(EdocForm.id.desc())):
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
        assert "노트북 구매" in who.get(f"/edoc?box=closed&kind={box}").text
    assert "노트북 구매" in kim.get("/edoc?box=closed&q=두 대").text
    assert "노트북 구매" not in kim.get("/edoc?box=closed&q=없는말").text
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


def _goods(**table) -> dict:
    """구분(선택)·단가·수량·금액(계산) 표"""

    def column(number, kind, label, **extra):
        return {"key": f"f{number}", "kind": kind, "label": label, "required": False, **extra}

    return {
        **column(2, "table", "품목"),
        "subtotal": True,
        "columns": [
            column(3, "select", "구분", options=["전산", "가구"]),
            column(4, "money", "단가"),
            column(5, "number", "수량", unit="개", decimals=0, min=None, max=None),
            column(
                6,
                "formula",
                "금액",
                left="f4",
                op="*",
                right="f5",
                constant=None,
                result="money",
                unit="",
                decimals=0,
            ),
        ],
        **table,
    }


def test_formula_and_subtotal_rules() -> None:
    raw = definition(
        fields=[
            TEXT,
            {
                **_goods(),
                "columns": [
                    {"kind": "text", "label": "구분"},
                    {"kind": "number", "label": "공급가"},
                    {
                        "kind": "formula",
                        "label": "세액",
                        "left": 1,
                        "op": "*",
                        "constant": "0.1",
                        "result": "number",
                        "decimals": 1,
                    },
                    {
                        "kind": "formula",
                        "label": "합계",
                        "left": 1,
                        "op": "+",
                        "right": 2,
                        "result": "money",
                        "required": True,
                    },
                ],
            },
        ]
    )
    cleaned = rules.clean_definition(raw, [])["fields"][1]
    rules._check_table(cleaned)
    supply, tax, total = (one["key"] for one in cleaned["columns"][1:])
    assert (
        cleaned["columns"][2] | {"left": supply, "right": None, "constant": "0.1"}
        == cleaned["columns"][2]
    )
    assert cleaned["columns"][3]["right"] == tax and cleaned["columns"][3]["required"] is False
    first = cleaned["columns"][0]["key"]
    row = rules.compute(cleaned["columns"], {first: "가", supply: "1234.5", total: "999"})
    assert (row[tax], row[total]) == ("123.5", "1358")
    assert rules.compute(cleaned["columns"], {supply: ""}) == {supply: ""}
    rows = [
        {first: "나", supply: "10"},
        {supply: "5"},
        {first: "가", supply: "1"},
        {first: "나", supply: "2"},
    ]
    rows = [rules.compute(cleaned["columns"], one) for one in rows]
    groups = rules.subtotals(cleaned, rows)
    assert [(name, at, sums[supply]) for name, at, sums in groups] == [
        ("나", [0, 3], "12"),
        ("가", [2], "1"),
        ("(빈 값)", [1], "5"),
    ]
    assert rules.subtotals(cleaned, rows[:1]) == []
    assert rules.subtotals({**cleaned, "subtotal": False}, rows) == []
    # 나눌 수 없거나 셈할 열이 맞지 않으면 비우거나 막는다.
    divide = {**cleaned["columns"][2], "op": "/", "constant": "0"}
    assert rules.compute([divide], {supply: "3"}) == {supply: "3"}
    for bad in (
        {"right": total},  # 뒤에 있는 계산 열
        {"left": None},
        {"right": None, "constant": None},
        {"left": first},  # 글 열
    ):
        columns = [*cleaned["columns"][:2], {**cleaned["columns"][2], **bad}, cleaned["columns"][3]]
        with pytest.raises(EdocError):
            rules._check_table({**cleaned, "columns": columns})
    with pytest.raises(EdocError):
        rules._check_table({**cleaned, "columns": cleaned["columns"][1:]})  # 첫 열이 숫자
    # 다음 문서로 넘길 때 계산 열은 옮기지 않고 받는 양식의 식으로 다시 낸다.
    source = {"columns": [{"key": "x", "kind": "number", "label": "공급가"}, cleaned["columns"][3]]}
    moved = rules._pass_rows(source, cleaned, [{"x": "100", total: "1"}])
    assert moved == [{supply: "100", tax: "10.0", total: "110"}]


def test_formula_is_computed_by_server_and_subtotals_shown(office) -> None:
    form = add_form(fields=[TEXT, _goods()])
    kim = browser(office.kim)
    rows = [
        {"f3": "가구", "f4": "200,000", "f5": "2", "f6": "1"},
        {"f3": "전산", "f4": "1,500,000", "f5": "3"},
        {"f3": "가구", "f4": "50000", "f5": "1"},
    ]
    post_id = submitted(kim, form, v_f2=json.dumps(rows))
    assert edoc(post_id).values["f2"] == [
        {"f3": "가구", "f4": "200000", "f5": "2", "f6": "400000"},
        {"f3": "전산", "f4": "1500000", "f5": "3", "f6": "4500000"},
        {"f3": "가구", "f4": "50000", "f5": "1", "f6": "50000"},
    ]
    page = kim.get(f"/edoc/{post_id}").text
    assert page.index("전산 소계") < page.index("가구 소계") < page.index("합계")
    assert "450,000원" in page and "4,950,000원" in page
    # 계산 열에만 값이 있는 행은 빈 행이다.
    assert draft(kim, form, v_f2=json.dumps([{"f6": "5"}])).status_code == 200
    assert edoc(saved(kim, form, v_f2=json.dumps([{"f6": "5"}]))).values.get("f2") is None


def test_links_open_from_the_document(office) -> None:
    def link(number, label):
        return {"key": f"f{number}", "kind": "link", "label": label, "required": False, "help": ""}

    table = {
        **link(3, "품목"),
        "kind": "table",
        "columns": [{**TEXT, "key": "f4", "label": "이름", "required": False}, link(5, "주소")],
    }
    form = add_form(fields=[TEXT, link(2, "상품 주소"), table])
    kim = browser(office.kim)
    assert 'type="url" name="v_f2"' in kim.get(f"/edoc/new/{form.id}").text
    post_id = submitted(
        kim,
        form,
        v_f2="https://shop.test/a?b=1&c=2",
        v_f3=json.dumps([{"f4": "책", "f5": "http://wiki.test/책"}]),
    )
    page = kim.get(f"/edoc/{post_id}").text
    rest = 'target="_blank" rel="noopener noreferrer">'
    assert f'<a href="https://shop.test/a?b=1&amp;c=2" {rest}' in page
    assert f'<a href="http://wiki.test/책" {rest}' in page
    for bad in (
        "javascript:alert(1)",
        "data:text/html,x",
        "ftp://shop.test",
        "//shop.test",
        "shop.test",
        "https://",
        "https://shop.test/a b",
        "https://shop.test:x/",
        "https://[",
        "https://shop.test/" + "a" * 2000,
    ):
        assert draft(kim, form, v_f2=bad).status_code == 400, bad
        assert draft(kim, form, v_f3=json.dumps([{"f5": bad}])).status_code == 400, bad


def test_document_shows_every_field_like_the_form(office) -> None:
    def item(number, kind, label, **extra):
        return {"key": f"f{number}", "kind": kind, "label": label, "required": False, **extra}

    form = add_form(
        fields=[
            TEXT,
            item(2, "multiselect", "구분", options=["가구", "전산"]),
            item(3, "check", "확인했습니다"),
            item(4, "date", "희망일"),
        ]
    )
    kim = browser(office.kim)
    post_id = submitted(kim, form, v_f2="전산")
    page = kim.get(f"/edoc/{post_id}").text
    assert '<dd class="edoc-value">두 대</dd>' in page
    assert page.count("☑") == 1 and page.count("☐") == 2
    assert re.search(r"희망일</dt>\s*<dd class=\"edoc-value muted\">-</dd>", page)
    # 비운 항목은 검색용 본문에 담지 않는다.
    body = one_of(select(Post).where(Post.id == post_id)).body_md
    assert "구분: 전산" in body and "희망일" not in body and "확인했습니다" not in body


def menu_numbers(who) -> list[int]:
    """왼쪽 메뉴의 개수: 처리할 것, 진행 중, 완료."""
    nav = who.get("/edoc").text.split('id="edoc-boxes"')[1].split("</ul>")[0]
    return [
        int(found.group(1)) if (found := re.search(r'unread-badge">(\d+)', row)) else 0
        for row in nav.split("<li>")[1:]
    ]


def test_document_moves_through_three_menus(desk) -> None:
    kim, park, han, jung = (browser(one) for one in (desk.kim, desk.park, desk.han, desk.jung))

    def menus(who) -> list[str]:
        return [
            one
            for one in ("todo", "doing", "closed")
            if "노트북 구매" in who.get(f"/edoc?box={one}").text
        ]

    post_id = desk.sent()
    # 승인되었지만 받은 부서의 처리가 남았다. 기안자에게는 안 본 결과로 센다.
    assert menus(kim) == ["doing"] and menu_numbers(kim) == [0, 1, 0]
    assert "mail-row unread" in kim.get("/edoc?box=doing").text
    kim.get(f"/edoc/{post_id}")
    assert menu_numbers(kim) == [0, 0, 0]
    assert menus(park) == ["doing"]
    assert menus(han) == menus(jung) == ["todo"]
    assert menu_numbers(han) == menu_numbers(jung) == [1, 0, 0]
    assert '<span class="tag blue">접수대기</span>' in han.get("/edoc").text
    ok(move(han, post_id, "accept"))
    assert menus(han) == ["todo"] and menus(jung) == ["doing"]
    assert '<span class="tag blue">접수 처리</span>' in han.get("/edoc").text
    ok(move(han, post_id, "finish"))
    for who in (kim, park, han, jung):
        assert menus(who) == ["closed"]
    assert menu_numbers(kim) == [0, 0, 1] and menu_numbers(han) == [0, 0, 0]
    page = kim.get(f"/edoc/{post_id}?box=closed&kind=mine").text
    assert 'href="/edoc?box=closed&kind=mine"' in page
    assert menu_numbers(kim) == [0, 0, 0]


def test_draft_and_rejected_document_in_menus(office) -> None:
    kim, park = browser(office.kim), browser(office.park)
    form = add_form()
    saved(kim, form)
    # 임시저장은 필터에만 나오고 전체와 메뉴 개수에는 넣지 않는다.
    assert "노트북 구매" not in kim.get("/edoc").text
    assert "노트북 구매" in kim.get("/edoc?box=todo&kind=draft").text
    assert menu_numbers(kim) == [0, 0, 0]
    post_id = submitted(kim, form, title="의자 구매")
    assert "의자 구매" in kim.get("/edoc?box=doing&kind=mine").text
    assert "의자 구매" in park.get("/edoc?box=todo&kind=turn").text
    assert "의자 구매" not in park.get("/edoc?box=todo&kind=receive").text
    ok(act(park, post_id, "reject", comment="다시"))
    assert menu_numbers(kim) == [0, 0, 1] and menu_numbers(park) == [0, 0, 0]
    assert "의자 구매" in park.get("/edoc?box=closed&kind=done").text
    # 모르는 값은 처음 화면으로 본다.
    assert kim.get("/edoc?box=mine&kind=x").status_code == 200


# 임시저장과 다시 기안 --------------------------------------------------------------------------


def test_draft_is_private_and_deletable(office) -> None:
    form = add_form(references=[office.lee.id])
    kim, park = browser(office.kim), browser(office.park)
    post_id = saved(kim, form)
    assert "노트북 구매" in kim.get("/edoc?box=todo&kind=draft").text
    for who in (park, browser(office.lee), admin_browser(office.admin)):
        assert who.get(f"/edoc/{post_id}").status_code == 404
        assert who.post(f"/edoc/{post_id}/delete").status_code == 404
    ok(kim.post(f"/edoc/{post_id}/delete"))
    assert kim.get(f"/edoc/{post_id}").status_code == 404
    assert "노트북 구매" not in kim.get("/edoc?box=todo&kind=draft").text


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


def revision(who, post_id: int) -> int:
    """회수·반려된 문서를 고치는 임시저장."""
    response = who.post(f"/edoc/{post_id}/revise")
    ok(response)
    return int(re.search(r"/edoc/(\d+)/edit", response.headers["HX-Redirect"]).group(1))


def test_revised_document_keeps_number_and_history(office) -> None:
    proof = {"key": "f2", "kind": "file", "label": "견적서", "required": True, "help": ""}
    form = add_form(fields=[TEXT, proof], steps=[pick_step()])
    kim, lee, park, choi = (browser(getattr(office, n)) for n in ("kim", "lee", "park", "choi"))
    to_lee = [{"key": "s1", "people": [office.lee.id]}]
    to_park = [{"key": "s1", "people": [office.park.id]}]
    files = [("v_f2", "old.pdf", b"x"), ("files", "b.pdf", b"y")]
    post_id = submitted(kim, form, line=to_lee, files=files, references=office.choi.id)
    number = edoc(post_id).number
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": "첫 대화"}))
    assert kim.post(f"/edoc/{post_id}/revise").status_code == 409
    ok(act(lee, post_id, "reject", "금액 확인"))
    assert lee.post(f"/edoc/{post_id}/revise").status_code == 409
    assert kim.post(f"/edoc/{post_id}/redraft").status_code == 409

    new_id = revision(kim, post_id)
    assert revision(kim, post_id) == new_id
    copied = {
        row.file_name: row.id
        for row in rows_of(select(Attachment).where(Attachment.post_id == new_id))
    }
    url = f"/edoc/{new_id}/edit"
    page = kim.get(url).text
    assert number in page and "2차로 다시 상신" in page
    kept = {"k_files": copied["b.pdf"], "line": to_park, "v_f1": "고친 내용", "title": "고친 제목"}
    changed = [("v_f2", "new.pdf", b"z")]
    # 고치는 동안 다른 사람은 마지막으로 상신한 내용만 본다.
    ok(draft(kim, form, action="draft", url=url, files=changed, **kept))
    assert lee.get(f"/edoc/{new_id}").status_code == 404
    page = lee.get(f"/edoc/{post_id}").text
    assert "기안자가 고치고 있습니다" in page and "고친" not in page.replace("고치고", "")
    assert "다시 상신 준비" in kim.get("/edoc?box=todo&kind=draft").text
    new_file = one_of(select(Attachment).where(Attachment.file_name == "new.pdf"))
    assert lee.get(f"/attachments/{new_file.id}").status_code == 404

    keep = {"k_f2": new_file.id, **kept}
    response = draft(kim, form, url=url, **keep)
    ok(response)
    assert response.headers["HX-Redirect"] == f"/edoc/{post_id}"
    again = edoc(post_id)
    assert (again.number, again.round, again.status) == (number, 2, "in_progress")
    assert [(row.user_id, row.status) for row in steps(post_id)] == [(office.park.id, "waiting")]
    assert kim.get(f"/edoc/{new_id}").status_code == 404
    assert "고친 제목" not in kim.get("/edoc?box=todo&kind=draft").text
    assert draft(kim, form, url=url, **keep).status_code in (404, 409)

    # 새 결재자는 고친 내용과 이력을 함께 보고, 반려했던 사람은 계속 보지만 처리하지 못한다.
    assert "고친 제목" in park.get("/todo").text
    assert "고친 제목" not in lee.get("/todo").text
    for who in (park, lee):
        page = who.get(f"/edoc/{post_id}").text
        now, past = page.split('id="rounds-title"')
        assert "고친 내용" in now and "new.pdf" in now and "2차 상신" in now
        assert "old.pdf" not in now and now.count("b.pdf") >= 1
        assert "금액 확인" in past and "old.pdf" in past and "b.pdf" in past
        assert "new.pdf" not in past and "고친 내용" not in past.split("edoc-actions")[0]
        old = one_of(
            select(Attachment).where(
                Attachment.file_name == "old.pdf", Attachment.post_id == post_id
            )
        )
        assert who.get(f"/attachments/{old.id}").status_code == 200
    assert "고친 제목" in lee.get("/edoc?box=doing&kind=done").text
    assert act(lee, post_id).status_code == 409
    # 이번에 고르지 않은 참조자는 더 보지 못한다.
    assert choi.get(f"/edoc/{post_id}").status_code == 404
    # 대화는 이어진다.
    assert "첫 대화" in park.get(f"/edoc/{post_id}/thread").text
    ok(park.post(f"/edoc/{post_id}/replies", data={"body": "이어서"}))
    ok(act(park, post_id))
    assert edoc(post_id).status == "approved"
    assert kim.post(f"/edoc/{post_id}/revise").status_code == 409
    assert edoc(post_id).number == number


def test_withdrawn_document_can_be_revised_twice(office) -> None:
    form = add_form()
    kim, park = browser(office.kim), browser(office.park)
    post_id = submitted(kim, form, v_f1="내용1")
    number = edoc(post_id).number
    for turn in (2, 3):
        ok(kim.post(f"/edoc/{post_id}/withdraw"))
        ok(draft(kim, form, url=f"/edoc/{revision(kim, post_id)}/edit", v_f1=f"내용{turn}"))
    assert edoc(post_id).round == 3 and edoc(post_id).number == number
    page = park.get(f"/edoc/{post_id}").text
    assert 'id="round-1"' in page and 'id="round-2"' in page and "내용1" in page
    assert kim.get("/edoc?box=doing&kind=mine").text.count(number) == 1
    assert "3차 상신" in kim.get("/edoc?box=doing&kind=mine").text
    ok(act(park, post_id))
    # 다음 문서는 건너뛴 번호 없이 이어진다.
    following = edoc(submitted(kim, form)).number
    assert int(following[-4:]) == int(number[-4:]) + 1


def test_revision_can_be_dropped_and_loses_to_stale_submit(office) -> None:
    from app.models import EdocPastStep, EdocRound

    form = add_form()
    kim, lee = browser(office.kim), browser(office.lee)
    post_id = submitted(kim, form, v_f1="처음")
    ok(kim.post(f"/edoc/{post_id}/withdraw"))
    dropped = revision(kim, post_id)
    response = kim.post(f"/edoc/{dropped}/delete")
    assert response.headers["HX-Redirect"] == f"/edoc/{post_id}"
    assert edoc(post_id).status == "withdrawn"
    again = revision(kim, post_id)
    assert again != dropped
    # 상신할 수 없으면 원래 문서도 이력도 그대로다.
    assert draft(kim, form, url=f"/edoc/{again}/edit", v_f1="").status_code == 400
    set_head(office.team, None)
    set_head(office.hq, None)
    assert draft(kim, form, url=f"/edoc/{again}/edit").status_code == 400
    assert edoc(post_id).status == "withdrawn" and edoc(post_id).round == 1
    assert not rows_of(select(EdocRound)) and not rows_of(select(EdocPastStep))
    assert len(steps(post_id)) == 1
    assert lee.get(f"/edoc/{again}").status_code == 404


def test_revision_copies_values_files_and_line(office) -> None:
    proof = {"key": "f2", "kind": "file", "label": "견적서", "required": True, "help": ""}
    form = add_form(fields=[TEXT, proof], steps=[pick_step()])
    kim, lee = browser(office.kim), browser(office.lee)
    line = [{"key": "s1", "people": [office.lee.id]}]
    files = [("v_f2", "a.pdf", b"x"), ("files", "b.pdf", b"y")]
    post_id = submitted(kim, form, line=line, files=files, references=office.choi.id)
    ok(act(lee, post_id, "reject", "다시"))
    new_id = revision(kim, post_id)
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
    assert edoc(post_id).status == "in_progress"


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
        for url in ("withdraw", "redraft", "revise"):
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
        assert "노트북 구매" in who.get("/edoc?box=todo&kind=receive").text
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
    assert "노트북 구매" in han.get("/edoc?box=closed&kind=done").text
    assert "노트북 구매" not in jung.get("/edoc?box=closed&kind=done").text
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
    copy = kim.post(f"/edoc/{post_id}/redraft").headers["HX-Redirect"]
    # 승인된 문서는 고치지 않고 새 문서로 기안하며, 양쪽에서 서로 찾을 수 있다.
    assert kim.post(f"/edoc/{post_id}/revise").status_code == 409
    form = one_of(select(EdocForm))
    ok(draft(kim, form, url=copy))
    new_id = int(re.search(r"\d+", copy).group())
    assert edoc(new_id).number in kim.get(f"/edoc/{post_id}").text
    assert edoc(post_id).number in kim.get(f"/edoc/{new_id}").text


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
    assert "노트북 구매" in moon.get("/edoc?box=doing&kind=received").text
    names = [row["name"] for row in moon.get(f"/edoc/{post_id}/team?q=").json()]
    assert sorted(names) == ["문", "한"]
    ok(move(moon, post_id, "transfer", new_id=desk.moon.id))
    ok(move(moon, post_id, "finish"))
    assert jung.get(f"/edoc/{post_id}/team?q=").status_code == 404


def test_accepted_document_is_handled_by_one_person(desk) -> None:
    post_id = desk.sent()
    han, jung, moon = browser(desk.han), browser(desk.jung), browser(desk.moon)
    for who in (han, jung, moon):
        assert "노트북 구매" in who.get("/edoc?box=todo&kind=receive").text
        assert "노트북 구매" not in who.get("/edoc?box=doing&kind=received").text
    ok(move(han, post_id, "accept"))
    places = ["todo&kind=process", "doing&kind=received", "doing&kind=received"]
    for who, where in zip((han, jung, moon), [f"/edoc?box={one}" for one in places], strict=True):
        assert "노트북 구매" not in who.get("/edoc?box=todo&kind=receive").text
        assert "처리 중(담당 한)" in who.get(where).text
    assert "노트북 구매" in han.get("/todo").text
    assert "노트북 구매" not in jung.get("/todo").text
    for who in (jung, moon):
        page = who.get(f"/edoc/{post_id}").text
        assert "한 님이 접수해 처리하고 있습니다" in page
        assert 'value="return"' not in page
        for action in ("accept", "return"):
            refused = move(who, post_id, action, comment="중복")
            assert refused.status_code == 409 and "이미 한 님이 접수했습니다" in refused.text
        assert move(who, post_id, "finish").status_code == 409
    ok(move(han, post_id, "finish"))
    for who in (han, jung, moon):
        assert "처리 완료(담당 한)" in who.get("/edoc?box=closed&kind=received").text
        assert "노트북 구매" not in who.get("/edoc?box=doing").text
    for who in (browser(desk.kim), browser(desk.lee)):
        assert "노트북 구매" not in who.get("/edoc?box=closed&kind=received").text


def test_head_returns_document_of_inactive_assignee(desk) -> None:
    post_id = desk.sent()
    ok(move(browser(desk.han), post_id, "accept"))
    deactivate(desk.han)
    ok(move(browser(desk.moon), post_id, "return", comment="담당자가 없습니다"))
    assert handoff(post_id).status == "returned"


def test_concurrent_accept_takes_one(desk) -> None:
    from app.services import edoc as engine
    from app.services import edoc_handoff

    post_id = desk.sent()
    one = handoff(post_id).id

    async def attempt(user_id):
        async with SessionLocal() as session:
            try:
                document = await engine.lock_edoc(session, post_id)
                await edoc_handoff.accept(session, document, one, user_id)
                await session.commit()
            except EdocError:
                return False
            return True

    async def race():
        return await asyncio.gather(attempt(desk.han.id), attempt(desk.jung.id))

    assert sorted(run(race())) == [False, True]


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


def test_handled_and_returned_stay_after_other_documents_are_sent(desk) -> None:
    """다른 문서가 나중에 전달되어도 할 일에서 사라지지 않는다."""
    kim, han = browser(desk.kim), browser(desk.han)
    form = desk.form()
    posts = [submitted(kim, form) for _ in range(3)]
    for post_id in posts:
        ok(act(browser(desk.park), post_id))
    returned, finished, _ = posts
    ok(move(han, returned, "accept"))
    ok(move(han, returned, "return", comment="보완"))
    ok(move(han, finished, "accept"))
    ok(move(han, finished, "finish"))
    page = kim.get("/todo").text
    assert "반송된 문서" in page and "처리가 끝난 문서" in page


# 연계 결재 -------------------------------------------------------------------------------------


NOTE = {"key": "f1", "kind": "text", "label": "품목", "required": True, "help": ""}


class Line(Desk):
    """구매요청(개발팀) → 구매품의(인사팀) → 지출(본사)로 이어지는 양식."""

    def __init__(self) -> None:
        super().__init__()
        common = {"pick_person": False, "assign": "fixed", "kind": "next"}
        mapping = [{"from": "f1", "to": "f1"}]
        self.pay = add_form(name="지출결의", code="PAY", fields=[NOTE])
        self.order = add_form(
            name="구매품의",
            code="PO",
            fields=[NOTE],
            handoff={
                **common,
                "departments": [self.hq.id],
                "next_form_id": self.pay.id,
                "mapping": mapping,
            },
        )
        self.request = add_form(
            name="구매요청",
            code="REQ",
            fields=[NOTE],
            handoff={
                **common,
                "departments": [self.hr.id],
                "next_form_id": self.order.id,
                "mapping": mapping,
            },
        )

    def accepted(self) -> int:
        """인사팀 한이 접수한 구매요청."""
        post_id = submitted(browser(self.kim), self.request, title="요청 제목")
        ok(act(browser(self.park), post_id))
        ok(move(browser(self.han), post_id, "accept"))
        return post_id

    def follow(self, post_id: int, who=None, **fields) -> int:
        """다음 문서를 만들어 상신한다."""
        who = who or browser(self.han)
        new_id = next_draft(who, post_id)
        ok(
            draft(
                who,
                self.order,
                url=f"/edoc/{new_id}/edit",
                **{"title": "품의 제목", **fields},
            )
        )
        return new_id


@pytest.fixture
def chain() -> Line:
    return Line()


def next_draft(who, post_id: int) -> int:
    response = who.post(f"/edoc/{post_id}/next")
    ok(response)
    return int(re.search(r"/edoc/(\d+)/edit", response.headers["HX-Redirect"]).group(1))


def test_next_document_is_filled_and_completes_previous(chain) -> None:
    kim, han, moon, choi = (browser(one) for one in (chain.kim, chain.han, chain.moon, chain.choi))
    post_id = chain.accepted()
    assert kim.post(f"/edoc/{post_id}/next").status_code == 409
    assert move(han, post_id, "finish").status_code == 409
    new_id = next_draft(han, post_id)
    assert edoc(new_id).values == {"f1": "두 대"}
    assert "요청 제목" in han.get(f"/edoc/{new_id}/edit").text
    assert next_draft(han, post_id) == new_id
    chain.follow(post_id)
    assert edoc(new_id).previous_post_id == post_id
    # 다음 문서가 결재 중이면 접수자는 기다린다.
    assert han.post(f"/edoc/{post_id}/next").status_code == 409
    assert move(han, post_id, "return", comment="a").status_code == 409
    assert move(moon, post_id, "transfer", new_id=chain.jung.id).status_code == 409
    assert counts(chain.han) == 0 and counts(chain.moon) == 1
    ok(act(moon, new_id))
    assert handoff(post_id).status == "done"
    assert handoff(new_id).status == "waiting"
    assert "처리가 끝난 문서" in kim.get("/todo").text
    # 세 번째 문서까지 이어진다.
    ok(move(choi, new_id, "accept"))
    last_id = next_draft(choi, new_id)
    extra = {"url": f"/edoc/{last_id}/edit", "v_f1": "지급"}
    assert "결재할 사람이 없습니다" in draft(choi, chain.pay, **extra).text
    page = kim.get(f"/edoc/{post_id}").text
    assert "구매품의" in page and "지출결의" in page


def test_previous_participants_see_only_status_of_next(chain) -> None:
    kim, park, han = browser(chain.kim), browser(chain.park), browser(chain.han)
    post_id = chain.accepted()
    new_id = chain.follow(post_id, v_f1="비밀 업체", files=[("files", "비밀.pdf", b"x")])
    file_id = one_of(select(Attachment)).id
    for who in (kim, park):
        page = who.get(f"/edoc/{post_id}").text
        assert "구매품의" in page and "결재 중" in page
        assert "품의 제목" not in page and f'href="/edoc/{new_id}"' not in page
        assert edoc(new_id).number not in page
        assert who.get(f"/edoc/{new_id}").status_code == 404
        assert who.get(f"/edoc/{new_id}/thread").status_code == 404
        assert who.get(f"/attachments/{file_id}").status_code == 404
        assert "품의 제목" not in who.get("/search?q=품의").text
    assert f'href="/edoc/{new_id}"' in han.get(f"/edoc/{post_id}").text


def test_next_participants_see_previous(chain) -> None:
    post_id = chain.accepted()
    lee = browser(chain.lee)
    data = definition(
        name="구매품의", code="PO", fields=[NOTE], steps=[pick_step()], allow_extra=True
    )
    publish_form(chain.order, {**data, "handoff": None}, 2)
    new_id = next_draft(browser(chain.han), post_id)
    fields = {
        "url": f"/edoc/{new_id}/edit",
        "line": [{"key": "s1", "people": [chain.lee.id]}],
        "references": chain.outsider.id,
    }
    ok(draft(browser(chain.han), chain.order, action="draft", **fields))
    assert lee.get(f"/edoc/{post_id}").status_code == 404
    ok(draft(browser(chain.han), chain.order, **fields))
    assert lee.get(f"/edoc/{post_id}").status_code == 200
    # 뒤 문서의 참조자는 앞 문서를 보지 못한다.
    out = browser(chain.outsider)
    assert out.get(f"/edoc/{new_id}").status_code == 200
    assert out.get(f"/edoc/{post_id}").status_code == 404
    assert admin_browser(chain.admin).get(f"/edoc/{post_id}").status_code == 404


def test_rejected_next_keeps_previous_and_can_be_redrafted(chain) -> None:
    kim, han, moon = browser(chain.kim), browser(chain.han), browser(chain.moon)
    post_id = chain.accepted()
    first = chain.follow(post_id)
    ok(act(moon, first, "reject", "업체 재선정"))
    assert edoc(post_id).status == "approved"
    assert handoff(post_id).status == "processing"
    assert counts(chain.han) >= 1
    assert "반려" in kim.get(f"/edoc/{post_id}").text
    # 다음 문서 기안을 눌러도 새로 만들지 않고 반려된 문서를 고친다.
    again = next_draft(han, post_id)
    assert edoc(again).revision_of == first
    ok(draft(han, chain.order, url=f"/edoc/{again}/edit"))
    assert edoc(first).status == "in_progress" and edoc(first).round == 2
    assert han.post(f"/edoc/{post_id}/next").status_code == 409
    ok(han.post(f"/edoc/{first}/withdraw"))
    assert handoff(post_id).status == "processing"
    again = next_draft(han, post_id)
    ok(draft(han, chain.order, url=f"/edoc/{again}/edit"))
    ok(act(moon, first))
    assert handoff(post_id).status == "done"


def test_draft_is_cut_off_when_previous_moves_on(chain) -> None:
    kim, han, jung = browser(chain.kim), browser(chain.han), browser(chain.jung)
    post_id = chain.accepted()
    stale = next_draft(han, post_id)
    ok(move(han, post_id, "transfer", new_id=chain.jung.id))
    assert draft(han, chain.order, url=f"/edoc/{stale}/edit").status_code == 409
    assert next_draft(jung, post_id) != stale
    ok(move(jung, post_id, "return", comment="예산 확인"))
    assert draft(han, chain.order, url=f"/edoc/{stale}/edit").status_code == 409
    ok(move(kim, post_id, "resend"))
    ok(move(han, post_id, "accept"))
    ok(draft(han, chain.order, url=f"/edoc/{stale}/edit"))


def test_deleted_draft_can_be_started_again(chain) -> None:
    han = browser(chain.han)
    post_id = chain.accepted()
    first = next_draft(han, post_id)
    ok(han.post(f"/edoc/{first}/delete"))
    assert next_draft(han, post_id) != first


def test_next_form_restrictions(chain) -> None:
    han = browser(chain.han)
    post_id = chain.accepted()
    change(update(EdocForm).where(EdocForm.id == chain.order.id).values(active=False))
    assert han.post(f"/edoc/{post_id}/next").status_code == 404
    ok(move(han, post_id, "return", comment="양식이 중지됨"))


def test_chain_publish_checks(chain) -> None:
    admin = admin_browser(chain.admin)

    def publish(form, **setting):
        base = {"kind": "next", "assign": "fixed", "departments": [chain.hr.id]}
        raw = definition(name=form.name, code=form.code, fields=[NOTE], handoff={**base, **setting})
        url = f"/admin/edoc-forms/{form.id}/publish"
        return admin.post(url, data={"data": json.dumps(raw)})

    draft_only = EdocForm(name="초안", code="Z")
    run(_add(draft_only))
    run(_add(EdocFormVersion(form_id=draft_only.id, definition=definition(code="Z"))))
    for target in (None, 999, chain.request.id, draft_only.id):
        assert publish(chain.request, next_form_id=target).status_code == 400, target
    # 지출 → 요청 → 품의 → 지출로 돌아오는 설정
    assert "돌아옵니다" in publish(chain.pay, next_form_id=chain.request.id).text
    bad = [{"from": "f1", "to": "f9"}]
    assert publish(chain.request, next_form_id=chain.order.id, mapping=bad).status_code == 400
    ok(publish(chain.request, next_form_id=chain.order.id, mapping=[{"from": "f1", "to": "f1"}]))
    publish_form(
        chain.pay,
        definition(name="지출결의", code="PAY", departments=[chain.team.id]),
        2,
    )
    assert "기안할 수 없습니다" in publish(chain.order, next_form_id=chain.pay.id).text
    for url in (f"/admin/edoc-forms/{chain.order.id}", f"/admin/edoc-forms/{draft_only.id}"):
        assert admin.get(url).status_code == 200
    assert "연계 결재" in admin.get(f"/admin/edoc-forms/{chain.order.id}/preview").text


def test_pass_values_moves_only_matching_values() -> None:
    def spec(key, kind, label="a", **extra):
        return {"key": key, "kind": kind, "label": label, **extra}

    fields = [
        spec("f1", "select", options=["가"]),
        spec("f2", "file"),
        spec(
            "f3",
            "table",
            columns=[spec("f4", "text", "품목"), spec("f5", "money", "단가")],
        ),
        spec("f6", "multiselect", options=["가", "나"]),
        spec("f7", "text"),
    ]
    targets = [
        spec("f1", "select", options=["나"]),
        spec("f2", "file"),
        spec(
            "f3",
            "table",
            columns=[spec("f8", "text", "품목"), spec("f9", "text", "단가")],
        ),
        spec("f6", "multiselect", options=["나"]),
        spec("f7", "number"),
    ]
    values = {
        "f1": "가",
        "f2": [1],
        "f3": [{"f4": "노트북", "f5": "10"}, {"f4": "", "f5": "5"}],
        "f6": ["가", "나"],
        "f7": "글",
    }
    mapping = [{"from": one["key"], "to": one["key"]} for one in fields]
    assert rules.pass_values(mapping, fields, targets, values) == {
        "f3": [{"f8": "노트북"}],
        "f6": ["나"],
    }


def test_purchase_samples_run_from_request_to_order(chain) -> None:
    admin = admin_browser(chain.admin)
    ok(admin.post("/admin/edoc-forms/samples"))
    codes = {form.code: form for form in rows_of(select(EdocForm))}
    for code in ("지출", "구매품의", "구매요청"):
        form = codes[code]
        data = one_of(select(EdocFormVersion).where(EdocFormVersion.form_id == form.id)).definition
        if data["handoff"]:
            data["handoff"]["departments"] = [chain.hr.id]
        url = f"/admin/edoc-forms/{form.id}/publish"
        ok(admin.post(url, data={"data": json.dumps(data)}))
    items = [{"f2": "노트북", "f3": "14인치", "f4": "2", "f5": "1500000", "f6": "3,000,000"}]
    kim, han = browser(chain.kim), browser(chain.han)
    fields = {
        "v_f1": json.dumps(items),
        "v_f7": "3,000,000",
        "v_f8": "2026-12-31",
        "v_f9": "신규 입사자 지급",
        "v_f10": "비품비",
    }
    for key in fields:
        bad = {**fields, key: ""}
        assert draft(kim, codes["구매요청"], **bad).status_code == 400, key
    post_id = submitted(kim, codes["구매요청"], **fields)
    ok(act(browser(chain.park), post_id))
    ok(move(han, post_id, "accept"))
    assert edoc(next_draft(han, post_id)).values == {
        "f1": [{"f2": "노트북", "f3": "14인치", "f4": "2", "f6": "3000000"}],
        "f9": "3000000",
        "f10": "비품비",
    }


def test_withdraw_tells_and_menu_always_has_draft_button(office) -> None:
    kim = browser(office.kim)
    post_id = submitted(kim, add_form())
    button = 'mail-compose" href="/edoc/new">상신하기'
    for url in ("/edoc", "/edoc/new", f"/edoc/{post_id}"):
        assert button in kim.get(url).text, url
    page = kim.get(f"/edoc/{post_id}").text
    assert "이 문서를 회수할까요?" in page
    response = kim.post(f"/edoc/{post_id}/withdraw")
    ok(response)
    told = json.loads(response.headers["HX-Trigger"])
    assert told == {"baro-toast": "문서를 회수했습니다. 고쳐서 다시 상신할 수 있습니다."}


# 통합 검색과 화면 갱신 -------------------------------------------------------------------------


def found(who, query: str) -> str:
    return who.get(f"/search?q={query}").text


def test_search_finds_readable_documents(chain) -> None:
    kim, han, out = browser(chain.kim), browser(chain.han), browser(chain.outsider)
    post_id = submitted(kim, chain.request, title="비품 신청", v_f1="모니터암")
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": "거치대 포함"}))
    number = edoc(post_id).number
    park = browser(chain.park)
    for query in ("비품", "모니터암", number):
        page = found(park, query)
        assert f'href="/edoc/{post_id}"' in page and number in page, query
        for who in (han, out, admin_browser(chain.admin)):
            assert f"/edoc/{post_id}" not in found(who, query), query
    assert f'href="/edoc/{post_id}#post-' in found(park, "거치대")
    assert f"/edoc/{post_id}" not in found(out, "거치대")
    # 범위를 좁힌 검색에는 나오지 않는다.
    assert f"/edoc/{post_id}" not in park.get("/search?q=비품&channel_id=1").text
    # 임시저장은 기안자만, 지운 뒤에는 아무도 찾지 못한다.
    ok(draft(kim, chain.pay, action="draft", title="숨은 문서"))
    assert "숨은 문서" in found(kim, "숨은")
    assert "숨은 문서" not in found(park, "숨은")
    ok(kim.post(f"/edoc/{latest_id()}/delete"))
    assert "숨은 문서" not in found(kim, "숨은")


def latest_id() -> int:
    return max(row.post_id for row in rows_of(select(Edoc)))


def test_readable_ids_match_access_of_each_document(chain) -> None:
    kim, han, moon = browser(chain.kim), browser(chain.han), browser(chain.moon)
    users = rows_of(select(User).where(User.status == "active"))

    def compare() -> set[tuple[str, int]]:
        async def load():
            listed, allowed = set(), set()
            async with SessionLocal() as session:
                ids = list(await session.scalars(select(Edoc.post_id)))
                for one in users:
                    user = await session.get(User, one.id)
                    query = await edoc_views.readable_ids(session, user.id)
                    listed |= {(user.name, i) for i in await session.scalars(query)}
                    authz = Authorizer(session, user)
                    allowed |= {(user.name, i) for i in ids if (await authz.edoc_access(i)).read}
            return listed, allowed

        listed, allowed = run(load())
        assert listed == allowed
        return listed

    # 초안, 결재 중, 전달, 처리, 이어진 초안·결재 중·반려·승인을 차례로 견준다.
    ok(draft(kim, chain.request, action="draft"))
    compare()
    data = definition(
        name="구매품의", code="PO", fields=[NOTE], steps=[pick_step()], allow_extra=True
    )
    publish_form(chain.order, {**data, "handoff": None}, 2)
    post_id = chain.accepted()
    compare()
    new_id = next_draft(han, post_id)
    seen = compare()
    assert (chain.lee.name, post_id) not in seen
    fields = {
        "url": f"/edoc/{new_id}/edit",
        "line": [{"key": "s1", "people": [chain.lee.id]}],
        "references": chain.outsider.id,
    }
    ok(draft(han, chain.order, **fields))
    seen = compare()
    assert (chain.lee.name, post_id) in seen
    assert (chain.outsider.name, post_id) not in seen
    ok(act(browser(chain.lee), new_id, "reject", "사유"))
    compare()
    # 다시 상신해 결재자와 참조자가 바뀌어도 같다. 반려했던 사람은 계속 본다.
    again = revision(han, new_id)
    compare()
    ok(
        draft(
            han,
            chain.order,
            url=f"/edoc/{again}/edit",
            line=[{"key": "s1", "people": [chain.moon.id]}],
        )
    )
    seen = compare()
    assert (chain.lee.name, new_id) in seen and (chain.lee.name, post_id) in seen
    assert (chain.outsider.name, new_id) not in seen
    for visibility in ("department", "all"):
        change(update(Edoc).where(Edoc.post_id == post_id).values(visibility=visibility))
        compare()
    assert moon.get(f"/edoc/{post_id}").status_code == 200


def marker(user) -> str:
    async def load():
        return (await count_state(user.id)).edoc_activity

    return run(load())


def test_activity_marker_follows_changes(chain) -> None:
    kim, park, han, moon = (browser(one) for one in (chain.kim, chain.park, chain.han, chain.moon))
    out = marker(chain.outsider)
    post_id = submitted(kim, chain.request)
    last = {"kim": marker(chain.kim)}

    def changed(user=None) -> bool:
        user = user or chain.kim
        before, last["kim"] = last["kim"], marker(user)
        return before != last["kim"]

    ok(kim.get(f"/edoc/{post_id}"))
    assert not changed()
    ok(park.post(f"/edoc/{post_id}/replies", data={"body": "확인"}))
    assert changed()
    reply_id = max(row.id for row in rows_of(select(Post)))
    ok(park.post(f"/edoc/replies/{reply_id}/edit", data={"body": "수정"}))
    assert changed()
    ok(park.post(f"/edoc/replies/{reply_id}/delete"))
    assert changed()
    ok(act(park, post_id))
    assert changed()
    ok(move(han, post_id, "accept"))
    assert changed()
    # 볼 수 없는 뒤 문서라도 상태는 앞 문서 화면에 나오므로 새로 그린다. 그 대화는 아니다.
    new_id = chain.follow(post_id)
    assert changed()
    ok(han.post(f"/edoc/{new_id}/replies", data={"body": "뒤 문서 대화"}))
    assert not changed()
    ok(act(moon, new_id))
    assert changed()
    assert marker(chain.outsider) == out


def test_reply_and_next_document_notify_viewers(chain, monkeypatch) -> None:
    told: list[set[int]] = []

    async def record(_session, user_ids) -> None:
        told.append(set(user_ids))

    post_id = chain.accepted()
    monkeypatch.setattr("app.services.edoc_handoff.publish_counts", record)
    ok(browser(chain.kim).post(f"/edoc/{post_id}/replies", data={"body": "급합니다"}))
    assert {chain.kim.id, chain.park.id, chain.han.id} <= told[-1]
    assert chain.outsider.id not in told[-1]
    chain.follow(post_id)
    assert chain.kim.id in told[-1] and chain.moon.id in told[-1]


def test_document_page_has_parts_to_refresh(chain) -> None:
    post_id = submitted(browser(chain.kim), chain.request)
    page = browser(chain.park).get(f"/edoc/{post_id}").text
    assert "data-edoc-view" in page and 'class="button primary edoc-jump"' in page
    assert "edoc-jump" not in browser(chain.kim).get(f"/edoc/{post_id}").text
    assert 'id="edoc-list"' in browser(chain.park).get("/edoc").text


# 답글 새 글 표시 --------------------------------------------------------------------------------


def test_new_replies_are_marked_until_thread_is_opened(chain) -> None:
    kim, park = browser(chain.kim), browser(chain.park)
    post_id = submitted(kim, chain.request)
    quiet = kim.get("/edoc?box=doing&kind=mine").text
    assert "edoc-new" not in quiet and "mail-dot" not in quiet
    assert counts(chain.kim) == 0
    ok(park.post(f"/edoc/{post_id}/replies", data={"body": "하나"}))
    ok(park.post(f"/edoc/{post_id}/replies", data={"body": "둘"}))
    page = kim.get("/edoc?box=doing&kind=mine").text
    assert "mail-row unread" in page and "답글 2" in page and "새 글 2" in page
    # 다른 결재함을 보고 있어도 탭에 표시가 남는다.
    assert "건 새로 볼 것" in kim.get("/edoc?box=todo").text
    assert "새 글 2" in kim.get(f"/edoc/{post_id}").text
    # 메뉴 배지에는 더하고, 내 할 일에는 더하지 않는다.
    assert counts(chain.kim) == 1

    async def todo():
        return (await count_state(chain.kim.id)).todo

    assert run(todo()) == 0
    # 쓴 사람과 무관한 사람에게는 뜨지 않는다. 박팀장의 1건은 결재 차례다.
    assert "새 글" not in park.get("/edoc?box=todo&kind=turn").text
    assert (counts(chain.park), counts(chain.outsider)) == (1, 0)
    # 문서를 여는 것만으로는 남고, 대화를 열면 사라진다.
    assert counts(chain.kim) == 1
    before = marker(chain.kim)
    ok(kim.get(f"/edoc/{post_id}/thread"))
    assert counts(chain.kim) == 0 and marker(chain.kim) != before
    page = kim.get("/edoc?box=doing&kind=mine").text
    assert "mail-row unread" not in page and "답글 2" in page


def test_replying_reads_and_deleted_reply_is_not_new(chain) -> None:
    kim, park = browser(chain.kim), browser(chain.park)
    post_id = submitted(kim, chain.request)
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": "하나"}))
    assert "새 글 1" in park.get("/edoc?box=todo&kind=turn").text
    ok(park.post(f"/edoc/{post_id}/replies", data={"body": "답"}))
    assert "새 글" not in park.get("/edoc?box=todo&kind=turn").text
    reply_id = max(row.id for row in rows_of(select(Post)))
    assert counts(chain.kim) == 1
    ok(park.post(f"/edoc/replies/{reply_id}/delete"))
    assert counts(chain.kim) == 0


def test_open_visibility_readers_are_not_told_of_replies(chain) -> None:
    post_id = chain.accepted()
    change(update(Edoc).where(Edoc.post_id == post_id).values(visibility="all"))
    ok(browser(chain.kim).post(f"/edoc/{post_id}/replies", data={"body": "문의"}))
    assert browser(chain.outsider).get(f"/edoc/{post_id}").status_code == 200
    assert counts(chain.outsider) == 0
    assert counts(chain.park) == 1


# 대화의 @멘션 ----------------------------------------------------------------------------------


def names_in(who, post_id: int, query: str = "") -> list[str]:
    response = who.get(f"/edoc/{post_id}/mention-candidates?q={query}")
    ok(response)
    return [row["insert"] for row in response.json()]


def todo(user) -> int:
    async def load():
        return (await count_state(user.id)).todo

    return run(load())


def test_mention_candidates_are_participants_only(chain) -> None:
    kim, park = browser(chain.kim), browser(chain.park)
    post_id = submitted(kim, chain.request)
    assert names_in(kim, post_id) == [chain.park.name]
    assert names_in(kim, post_id, chain.outsider.name) == []
    assert browser(chain.outsider).get(f"/edoc/{post_id}/mention-candidates").status_code == 404
    assert (
        f'data-mentions="/edoc/{post_id}/mention-candidates"'
        in park.get(f"/edoc/{post_id}/thread").text
    )
    # 접수 부서로 전달되면 접수자도 부를 수 있다.
    ok(act(park, post_id))
    assert chain.han.name in names_in(kim, post_id)
    # 같은 이름이 또 있으면 번호를 붙인다.
    run(_add(User(name=chain.park.name, email="same@test.local", password_hash="x")))
    assert f"{chain.park.name}#{chain.park.id}" in names_in(kim, post_id)


def test_mention_asks_to_confirm_and_sends_push(chain) -> None:
    kim, park = browser(chain.kim), browser(chain.park)
    post_id = submitted(kim, chain.request)
    before = todo(chain.park)
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": f"@{chain.park.name} 확인해 주세요"}))
    reply_id = max(row.id for row in rows_of(select(Post)))
    row = one_of(select(MentionAck))
    assert (row.post_id, row.user_id, row.acked_at) == (reply_id, chain.park.id, None)
    sent = rows_of(select(PushOutbox).where(PushOutbox.kind == "mention"))
    assert [(one.post_id, one.user_id) for one in sent] == [(reply_id, chain.park.id)]
    assert todo(chain.park) == before + 1
    page = park.get("/todo").text
    assert f'href="/edoc/{post_id}#post-{reply_id}"' in page
    url = f"/edoc/replies/{reply_id}/ack"
    assert f'hx-post="{url}"' in park.get(f"/edoc/{post_id}/thread").text
    mine = kim.get(f"/edoc/{post_id}/thread").text
    assert "0/1 확인" in mine and url not in mine
    assert kim.post(url).status_code == 403
    assert browser(chain.outsider).post(url).status_code == 404
    seen = marker(chain.kim)
    response = park.post(url)
    ok(response)
    assert "1/1 확인" in response.text and url not in response.text
    assert todo(chain.park) == before
    assert marker(chain.kim) != seen


def test_mention_outside_document_is_refused(chain) -> None:
    kim = browser(chain.kim)
    post_id = submitted(kim, chain.request)
    posts = len(rows_of(select(Post)))
    response = kim.post(f"/edoc/{post_id}/replies", data={"body": f"@{chain.outsider.name} 보세요"})
    assert response.status_code == 400
    assert "멘션할 수 없습니다" in response.json()["detail"]
    assert len(rows_of(select(Post))) == posts
    assert rows_of(select(MentionAck)) == []


def test_mention_follows_edit_delete_and_closing(chain) -> None:
    kim, park = browser(chain.kim), browser(chain.park)
    post_id = submitted(kim, chain.request)
    base = todo(chain.park)
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": "그냥 글"}))
    reply_id = max(row.id for row in rows_of(select(Post)))
    edit = f"/edoc/replies/{reply_id}/edit"
    ok(kim.post(edit, data={"body": f"@{chain.park.name} 봐 주세요"}))
    assert todo(chain.park) == base + 1
    ok(kim.post(edit, data={"body": "다시 그냥 글"}))
    assert todo(chain.park) == base
    ok(kim.post(edit, data={"body": f"@{chain.park.name} 봐 주세요"}))
    ok(kim.post(f"/edoc/replies/{reply_id}/delete"))
    assert todo(chain.park) == base
    # 회수되어 대화가 닫혀도 받은 멘션은 확인할 수 있다.
    ok(kim.post(f"/edoc/{post_id}/replies", data={"body": f"@{chain.park.name} 회수할게요"}))
    reply_id = max(row.id for row in rows_of(select(Post)))
    ok(kim.post(f"/edoc/{post_id}/withdraw"))
    response = park.post(f"/edoc/replies/{reply_id}/ack")
    ok(response)
    assert "1/1 확인" in response.text
    assert todo(chain.park) == 0


def test_attendance_sample_runs_to_receiver(desk) -> None:
    from app.services.edoc_rules import samples

    data = next(one for one in samples() if one["code"] == "근태")
    data["handoff"]["departments"] = [desk.hr.id]
    form = add_form(**data)
    kim, han = browser(desk.kim), browser(desk.han)
    values = {
        "title": "연차 신청",
        "v_f1": "오전 반차",
        "v_f2": ["2026-12-14", "2026-12-14"],
        "v_f4": "0.5",
        "v_f5": "병원 진료",
        "v_f7": desk.park.id,
    }
    for bad in ({"v_f1": ""}, {"v_f2": ["", ""]}, {"v_f4": "0.25"}, {"v_f5": ""}):
        assert draft(kim, form, **{**values, **bad}).status_code == 400, bad
    assert "업무 대행자" in kim.get(f"/edoc/new/{form.id}").text
    post_id = submitted(kim, form, **values)
    ok(act(browser(desk.park), post_id))
    page = han.get(f"/edoc/{post_id}").text
    assert "오전 반차" in page and "0.5" in page and "병원 진료" in page
    ok(move(han, post_id, "accept"))
    ok(move(han, post_id, "finish"))
    assert handoff(post_id).status == "done"
