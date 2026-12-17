"""전자결재 양식의 규칙과 입력 값 검사(edoc_channel.md 4절). DB를 쓰지 않는다.

워크플로우와 겹치는 항목 종류는 flow_rules의 검사를 그대로 쓴다.
"""

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from urllib.parse import urlsplit

from app.services import flow_rules
from app.services.flow_rules import (
    MAX_PEOPLE,
    FlowError,
    FormData,
    Keys,
    clean_field,
    clean_number,
    clean_text,
)

FIELD_KINDS = {
    "text": "한 줄 글",
    "markdown": "여러 줄 글",
    "number": "숫자",
    "money": "금액(원)",
    "date": "날짜",
    "period": "기간",
    "select": "선택",
    "multiselect": "여러 개 선택",
    "person": "사용자 선택",
    "department": "부서 선택",
    "check": "체크",
    "link": "링크",
    "file": "파일",
    "table": "표",
}
COLUMN_KINDS = {
    "text": "한 줄 글",
    "number": "숫자",
    "money": "금액(원)",
    "date": "날짜",
    "select": "선택",
    "link": "링크",
    "formula": "계산",
}
# 계산 열은 같은 행의 두 열, 또는 한 열과 고정 수를 셈한다.
FORMULA_OPS = {"*": "×", "/": "÷", "+": "+", "-": "−"}
FORMULA_RESULTS = {"number": "숫자", "money": "금액(원)"}
# 합계를 내는 열과 부분합의 기준이 될 수 있는 첫 열
NUMERIC_KINDS = ("number", "money", "formula")
GROUP_KINDS = ("text", "select", "date")
STEP_KINDS = {"approve": "결재", "agree": "합의"}
ASSIGN_KINDS = {
    "drafter_head": "기안 부서장",
    "upper_head": "상위 부서장",
    "dept_head": "특정 부서의 부서장",
    "user": "특정 사용자",
    "pick": "기안자가 선택",
}
PICK_SCOPES = {"all": "전체 사용자", "department": "기안 부서", "list": "명단"}
PERSON_SCOPES = {"all": "전체 사용자", "department": "기안 부서", "listed": "특정 부서"}
HANDOFF_KINDS = {"receive": "수신 처리", "next": "연계 결재"}
# 첨부는 복사하지 않고 앞 문서 링크로 본다.
UNMAPPED_KINDS = {"file"}
HANDOFF_ASSIGNS = {"fixed": "양식에 정한 부서", "pick": "기안자가 선택"}
VISIBILITIES = {
    "participants": "참여자만",
    "department": "승인된 뒤 기안 부서도",
    "all": "승인된 뒤 모두",
}

MAX_FIELDS = 30
MAX_COLUMNS = 10
MAX_ROWS = 100
MAX_STEPS = 12
MAX_GUIDE = 5_000
MAX_LINE = 20
MAX_TABLE_JSON = 200_000
MAX_LINK = 2_000
CODE = re.compile(r"^[0-9A-Z가-힣]{1,10}$")


class EdocError(ValueError):
    """사용자에게 그대로 보여 줄 문구를 담는다. stale은 그 사이 상황이 바뀐 경우다."""

    def __init__(self, message: str, stale: bool = False) -> None:
        super().__init__(message)
        self.stale = stale


def empty_definition(name: str, code: str) -> dict:
    return {
        "name": name,
        "code": code,
        "description": "",
        "title_help": "",
        "guide": "",
        "departments": [],
        "retention_years": 5,
        "visibility": "participants",
        "fields": [],
        "steps": [{"key": "s1", "kind": "approve", "assign": "drafter_head", "label": "부서장"}],
        "self_complete": False,
        "allow_extra": False,
        "references": [],
        "handoff": None,
    }


# 양식 정리 -------------------------------------------------------------------------------------


def clean_code(value: str) -> str:
    code = value.strip().upper()
    if not CODE.match(code):
        raise EdocError("문서번호 머리글은 한글·영문·숫자 10자까지입니다.")
    return code


def _ids(value: object, limit: int = MAX_PEOPLE) -> list[int]:
    """화면에서 온 번호 목록."""
    if value in (None, ""):
        return []
    if not isinstance(value, list) or not all(
        type(one) is int and 0 < one < 2**31 for one in value
    ):
        raise EdocError("설정 형식이 맞지 않습니다.")
    found = list(dict.fromkeys(value))
    if len(found) > limit:
        raise EdocError(f"{limit}개까지 고를 수 있습니다.")
    return found


def _known(definitions: Iterable[Mapping]) -> Keys:
    """지금까지 쓴 항목과 열의 번호. 다른 뜻으로 다시 쓰지 않게 한다."""
    return Keys(
        [
            {"key": "s0", "fields": [*items, *(col for one in items for col in columns(one))]},
            *[{"key": step["key"], "fields": []} for step in definition["steps"]],
        ]
        for definition in definitions
        for items in [definition["fields"]]
    )


def columns(spec: Mapping) -> list[dict]:
    return spec.get("columns") or [] if spec["kind"] == "table" else []


def _clean_one(raw: object, keys: Keys, used: set[str]) -> dict:
    result = clean_field(raw, keys, used, "입력 항목", FIELD_KINDS)
    if result["kind"] == "person":
        scope = raw.get("scope") or "all"
        if scope not in PERSON_SCOPES:
            raise EdocError("설정 형식이 맞지 않습니다.")
        result["scope"] = scope
        result["department_id"] = None
        if scope == "listed":
            found = _ids([raw.get("department_id")] if raw.get("department_id") else [])
            result["department_id"] = found[0] if found else None
    elif result["kind"] == "table":
        rows = raw.get("columns") or []
        if not isinstance(rows, list) or len(rows) > MAX_COLUMNS:
            raise EdocError(f"'{result['label']}': 열은 {MAX_COLUMNS}개까지입니다.")
        result["columns"] = [
            clean_field(row, keys, used, f"'{result['label']}' 표의", COLUMN_KINDS) for row in rows
        ]
        for row, column in zip(rows, result["columns"], strict=True):
            if column["kind"] == "formula":
                _clean_formula(row, column, result["columns"])
        result["subtotal"] = bool(raw.get("subtotal"))
    return result


def _clean_formula(raw: Mapping, column: dict, columns: Sequence[Mapping]) -> None:
    """계산 열. 편집 화면은 셈할 열을 보낸 목록의 순번으로, 저장된 정의는 열 번호로 가리킨다.

    새로 더한 열도 바로 고를 수 있게 순번을 받고, 저장할 때 번호로 바꾼다.
    가리키는 열이 없으면 비워 두고 발행할 때 막는다(check_publish).
    """
    keys = [one["key"] for one in columns]

    def ref(value: object) -> str | None:
        if type(value) is int and 0 <= value < len(keys):
            return keys[value]
        return value if isinstance(value, str) and value in keys else None

    op, result = raw.get("op") or "*", raw.get("result") or "number"
    if op not in FORMULA_OPS or result not in FORMULA_RESULTS:
        raise EdocError("설정 형식이 맞지 않습니다.")
    where = f"'{column['label']}'"
    right = ref(raw.get("right"))
    constant = None if right else clean_number(raw.get("constant"), f"{where} 고정 수")
    try:
        decimals = int(raw.get("decimals") or 0) if result == "number" else 0
    except (TypeError, ValueError) as error:
        raise EdocError(f"{where}: 소수 자릿수를 확인해 주세요.") from error
    if not 0 <= decimals <= 6:
        raise EdocError(f"{where}: 소수 자릿수는 6까지입니다.")
    column |= {
        "required": False,
        "left": ref(raw.get("left")),
        "op": op,
        "right": right,
        "constant": constant,
        "result": result,
        "unit": clean_text(raw, "unit", 20, f"{where} 단위") if result == "number" else "",
        "decimals": decimals,
    }


def _clean_step(raw: object, keys: Keys, used: set[str]) -> dict:
    if not isinstance(raw, Mapping):
        raise EdocError("설정 형식이 맞지 않습니다.")
    kind, assign = raw.get("kind"), raw.get("assign")
    if kind not in STEP_KINDS or assign not in ASSIGN_KINDS:
        raise EdocError("설정 형식이 맞지 않습니다.")
    key = raw.get("key")
    known = keys.steps.get(key) if isinstance(key, str) else None
    if known is None or key in used:
        key = keys.new("s")
    used.add(key)
    step: dict = {
        "key": key,
        "kind": kind,
        "assign": assign,
        "label": clean_text(raw, "label", 50, "단계 이름") or ASSIGN_KINDS[assign],
    }
    if assign == "dept_head":
        found = _ids([raw.get("department_id")] if raw.get("department_id") else [])
        step["department_id"] = found[0] if found else None
    if assign == "user":
        step["people"] = _ids(raw.get("people"), 1 if kind == "approve" else MAX_PEOPLE)
    if assign == "pick":
        scope = raw.get("scope") or "all"
        if scope not in PICK_SCOPES:
            raise EdocError("설정 형식이 맞지 않습니다.")
        step["scope"] = scope
        step["people"] = _ids(raw.get("people")) if scope == "list" else []
        step["optional"] = bool(raw.get("optional"))
    return step


def _clean_handoff(raw: object, fields: Sequence[Mapping]) -> dict | None:
    """승인 후 전달. 없으면 None이다."""
    if not raw:
        return None
    if (
        not isinstance(raw, Mapping)
        or raw.get("kind") not in HANDOFF_KINDS
        or raw.get("assign") not in HANDOFF_ASSIGNS
    ):
        raise EdocError("설정 형식이 맞지 않습니다.")
    departments = _ids(raw.get("departments"), 100)
    result = {
        "kind": raw["kind"],
        "assign": raw["assign"],
        # 고정이면 하나, 기안자가 선택하면 고를 수 있는 부서(비면 전체)
        "departments": departments[:1] if raw["assign"] == "fixed" else departments,
        "pick_person": bool(raw.get("pick_person")),
    }
    if raw["kind"] == "next":
        next_form = _ids([raw.get("next_form_id")] if raw.get("next_form_id") else [])
        result["next_form_id"] = next_form[0] if next_form else None
        result["mapping"] = _clean_mapping(raw.get("mapping"), fields)
    return result


def _clean_mapping(raw: object, fields: Sequence[Mapping]) -> list[dict]:
    """넘겨줄 항목. 빠졌거나 종류가 바뀐 항목의 연결은 버린다."""
    if raw in (None, ""):
        return []
    if not isinstance(raw, list) or len(raw) > MAX_FIELDS:
        raise EdocError("설정 형식이 맞지 않습니다.")
    own = {one["key"] for one in fields if one["kind"] not in UNMAPPED_KINDS}
    found: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            raise EdocError("설정 형식이 맞지 않습니다.")
        source, target = item.get("from"), item.get("to")
        if not isinstance(source, str) or not isinstance(target, str):
            raise EdocError("설정 형식이 맞지 않습니다.")
        if source in own:
            found.setdefault(target[:10], source)
    return [{"from": source, "to": target} for target, source in found.items()]


def check_mapping(
    mapping: Sequence[Mapping], fields: Sequence[Mapping], next_fields: Sequence[Mapping]
) -> None:
    """발행할 때, 넘겨줄 항목의 종류가 서로 같은지 본다."""
    sources = {one["key"]: one for one in fields}
    targets = {one["key"]: one for one in next_fields}
    for pair in mapping:
        source, target = sources[pair["from"]], targets.get(pair["to"])
        if target is None or target["kind"] != source["kind"]:
            raise EdocError(
                f"승인 후 전달: '{source['label']}'을(를) 넘겨받을 항목을 다시 골라 주세요."
            )


def pass_values(
    mapping: Sequence[Mapping],
    fields: Sequence[Mapping],
    next_fields: Sequence[Mapping],
    values: Mapping,
) -> dict:
    """앞 문서의 값을 다음 문서의 항목으로 옮긴다. 그 사이 양식이 바뀌어 맞지 않는 것은 뺀다."""
    sources = {one["key"]: one for one in fields}
    targets = {one["key"]: one for one in next_fields}
    found = {}
    for pair in mapping:
        source, target = sources.get(pair["from"]), targets.get(pair["to"])
        value = values.get(pair["from"])
        if source is None or target is None or source["kind"] != target["kind"] or not value:
            continue
        kind = target["kind"]
        if kind in UNMAPPED_KINDS:
            continue
        if kind == "select":
            value = value if value in target["options"] else None
        elif kind == "multiselect":
            value = [one for one in value if one in target["options"]]
        elif kind == "table":
            value = _pass_rows(source, target, value)
        if value:
            found[target["key"]] = value
    return found


def _pass_rows(source: Mapping, target: Mapping, rows: Sequence[Mapping]) -> list[dict]:
    """표는 이름과 종류가 같은 열끼리 옮긴다."""
    known = {(one["label"], one["kind"]): one["key"] for one in source["columns"]}
    pairs = [
        (known[one["label"], one["kind"]], one)
        for one in target["columns"]
        if (one["label"], one["kind"]) in known and one["kind"] != "formula"
    ]
    found = []
    for row in rows:
        cells = {}
        for key, column in pairs:
            value = row.get(key)
            if column["kind"] == "select" and value not in column["options"]:
                value = None
            if value not in (None, ""):
                cells[column["key"]] = value
        if cells:
            found.append(compute(target["columns"], cells))
    return found


def _clean_guide(value: object) -> str:
    """기안 화면 위에 보여 줄 작성 안내(마크다운). 줄바꿈을 살린다."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EdocError("설정 형식이 맞지 않습니다.")
    value = value.replace("\r\n", "\n").strip()
    if len(value) > MAX_GUIDE:
        raise EdocError(f"작성 안내: {MAX_GUIDE:,}자까지 쓸 수 있습니다.")
    return value


def clean_definition(raw: object, earlier: Iterable[Mapping]) -> dict:
    """화면에서 온 양식을 정리한다. earlier는 이 양식의 이전 판과 초안이다."""
    if not isinstance(raw, Mapping):
        raise EdocError("설정 형식이 맞지 않습니다.")
    fields, steps = raw.get("fields") or [], raw.get("steps") or []
    if not isinstance(fields, list) or not isinstance(steps, list):
        raise EdocError("설정 형식이 맞지 않습니다.")
    if len(fields) > MAX_FIELDS:
        raise EdocError(f"입력 항목은 {MAX_FIELDS}개까지입니다.")
    if len(steps) > MAX_STEPS:
        raise EdocError(f"결재 단계는 {MAX_STEPS}개까지입니다.")
    code = raw.get("code") or ""
    visibility = raw.get("visibility") or "participants"
    if not isinstance(code, str) or visibility not in VISIBILITIES:
        raise EdocError("설정 형식이 맞지 않습니다.")
    try:
        years = int(raw.get("retention_years") or 5)
    except (TypeError, ValueError) as error:
        raise EdocError("보존 연한을 숫자로 적어 주세요.") from error
    if not 1 <= years <= 100:
        raise EdocError("보존 연한은 1~100년입니다.")
    keys = _known(earlier)
    try:
        name = clean_text(raw, "name", 100, "양식 이름")
        if not name:
            raise EdocError("양식 이름을 적어 주세요.")
        used: set[str] = set()
        used_steps: set[str] = set()
        cleaned = [_clean_one(one, keys, used) for one in fields]
        return {
            "name": name,
            "code": clean_code(code),
            "description": clean_text(raw, "description", 200, "설명"),
            "title_help": clean_text(raw, "title_help", 200, "제목 도움말"),
            "guide": _clean_guide(raw.get("guide")),
            "departments": _ids(raw.get("departments"), 100),
            "retention_years": years,
            "visibility": visibility,
            "fields": cleaned,
            "steps": [_clean_step(one, keys, used_steps) for one in steps],
            "self_complete": bool(raw.get("self_complete")),
            "allow_extra": bool(raw.get("allow_extra")),
            "references": _ids(raw.get("references")),
            "handoff": _clean_handoff(raw.get("handoff"), cleaned),
        }
    except FlowError as error:
        raise EdocError(str(error)) from error


def _check_table(spec: Mapping) -> None:
    """계산 열은 숫자·금액 열이나 자기보다 앞의 계산 열만 셈한다. 그래야 순서대로 한 번에 낸다."""
    columns = spec["columns"]
    for at, column in enumerate(columns):
        if column["kind"] != "formula":
            continue
        before = {
            one["key"]
            for index, one in enumerate(columns)
            if one["kind"] in ("number", "money") or one["kind"] == "formula" and index < at
        }
        if column["left"] not in before or column["right"] and column["right"] not in before:
            raise EdocError(f"'{column['label']}': 계산할 열을 다시 골라 주세요.")
        if not column["right"] and column["constant"] is None:
            raise EdocError(f"'{column['label']}': 셈할 고정 수를 적어 주세요.")
    if spec.get("subtotal"):
        if columns[0]["kind"] not in GROUP_KINDS:
            raise EdocError(f"'{spec['label']}': 부분합은 첫 열이 글·선택·날짜일 때 냅니다.")
        if not any(one["kind"] in NUMERIC_KINDS for one in columns):
            raise EdocError(
                f"'{spec['label']}': 부분합을 내려면 숫자·금액·계산 열이 있어야 합니다."
            )


def check_publish(definition: Mapping, active: set[int], departments: set[int]) -> None:
    """발행할 때의 검사. active는 활성 사용자, departments는 있는 소속이다."""
    for spec in definition["fields"]:
        for one in [spec, *columns(spec)]:
            if one["kind"] in ("select", "multiselect") and not one["options"]:
                raise EdocError(f"'{one['label']}': 선택지를 적어 주세요.")
        if spec["kind"] == "table" and not spec["columns"]:
            raise EdocError(f"'{spec['label']}': 표의 열을 하나 이상 더해 주세요.")
        if spec["kind"] == "table":
            _check_table(spec)
        if spec.get("scope") == "listed" and spec.get("department_id") not in departments:
            raise EdocError(f"'{spec['label']}': 사용자를 고를 부서를 정해 주세요.")
    if set(definition["departments"]) - departments:
        raise EdocError("기안할 수 있는 소속에 없는 소속이 있습니다.")
    if set(definition["references"]) - active:
        raise EdocError("참조자에 비활성인 사용자가 있습니다.")
    handoff = definition.get("handoff")
    if handoff and handoff["assign"] == "fixed" and not handoff["departments"]:
        raise EdocError("승인 후 전달: 접수 부서를 정해 주세요.")
    if handoff and set(handoff["departments"]) - departments:
        raise EdocError("승인 후 전달: 없는 부서가 있습니다.")
    steps = definition["steps"]
    if definition["self_complete"]:
        if steps or definition["allow_extra"]:
            raise EdocError("기안자 본인 완료 양식에는 결재 단계를 둘 수 없습니다.")
        return
    for step in steps:
        if step["assign"] == "dept_head" and step["department_id"] not in departments:
            raise EdocError(f"'{step['label']}': 부서를 정해 주세요.")
        needs_people = step["assign"] == "user" or step.get("scope") == "list"
        if needs_people and not step["people"]:
            raise EdocError(f"'{step['label']}': 사람을 한 명 이상 정해 주세요.")
        if needs_people and set(step["people"]) - active:
            raise EdocError(f"'{step['label']}'에 비활성인 사용자가 있습니다.")
    if not definition["allow_extra"] and not any(step["kind"] == "approve" for step in steps):
        raise EdocError("결재 단계를 하나 이상 두거나 '기안자 본인 완료'를 켜 주세요.")


# 입력 값 ---------------------------------------------------------------------------------------


@dataclass
class Parsed:
    values: dict
    # 고른 사람과 부서. 있는지는 부르는 쪽이 DB에서 확인한다. (항목, 번호들)
    people: list[tuple[dict, list[int]]] = field(default_factory=list)
    departments: list[int] = field(default_factory=list)


def _table_rows(spec: Mapping, raw: str) -> list[dict]:
    """표는 [{열 번호: 값}] 모양의 JSON 한 덩어리로 온다. 빈 행은 뺀다."""
    if not raw:
        return []
    if len(raw) > MAX_TABLE_JSON:
        raise EdocError(f"{spec['label']}: 표가 너무 큽니다.")
    try:
        rows = json.loads(raw)
    except ValueError as error:
        raise EdocError(f"{spec['label']}: 표의 형식이 맞지 않습니다.") from error
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise EdocError(f"{spec['label']}: 표의 형식이 맞지 않습니다.")
    entered = {one["key"] for one in spec["columns"] if one["kind"] != "formula"}
    found = []
    for row in rows:
        cells = {}
        for column in spec["columns"]:
            value = row.get(column["key"], "")
            if not isinstance(value, str):
                raise EdocError(f"{spec['label']}: 표의 형식이 맞지 않습니다.")
            cells[column["key"]] = value.strip()
        # 계산 열은 서버가 다시 내므로 빈 행인지 볼 때 세지 않는다.
        if any(value for key, value in cells.items() if key in entered):
            found.append(cells)
    if len(found) > MAX_ROWS:
        raise EdocError(f"{spec['label']}: {MAX_ROWS}행까지 쓸 수 있습니다.")
    return found


def _money(text: str, label: str) -> str | None:
    try:
        value = clean_number(text.replace(",", "").replace("원", ""), label)
    except FlowError as error:
        raise EdocError(str(error)) from error
    if value is None:
        return None
    number = Decimal(value)
    if number != number.to_integral_value():
        raise EdocError(f"{label}: 금액은 원 단위로 적어 주세요.")
    return str(int(number))


def _date(text: str, label: str) -> str | None:
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as error:
        raise EdocError(f"{label}: 날짜를 확인해 주세요.") from error


def _link(text: str, label: str) -> str:
    """문서에서 누를 수 있는 주소가 되므로 http와 https만 받는다(javascript: 같은 주소를 막는다)."""
    if not text:
        return ""
    if len(text) > MAX_LINK:
        raise EdocError(f"{label}: 링크는 {MAX_LINK:,}자까지 쓸 수 있습니다.")
    try:
        parts = urlsplit(text)
        good = parts.scheme in ("http", "https") and bool(parts.hostname)
        _ = parts.port  # 숫자가 아닌 포트면 ValueError
    except ValueError:
        good = False
    if not good or re.search(r"[\s\x00-\x1f\x7f]", text):
        raise EdocError(f"{label}: 링크는 http:// 또는 https://로 시작하는 주소로 적어 주세요.")
    return text


def parse_values(fields: Sequence[dict], data: FormData, *, require: bool) -> Parsed:
    """항목의 값을 검사한다. require가 False면(임시저장) 필수 검사만 건너뛴다."""
    parsed = Parsed({})
    for spec in fields:
        key, kind, label = spec["key"], spec["kind"], spec["label"]
        given = [value.strip() for value in data.texts.get(key, [])]
        first = given[0] if given else ""
        value: object
        if kind == "money":
            value = _money(first, label)
        elif kind == "period":
            start = _date(first, label)
            end = _date(given[1] if len(given) > 1 else "", label)
            if start and end and end < start:
                raise EdocError(f"{label}: 끝나는 날이 시작하는 날보다 빠릅니다.")
            if (require and (start or end) or require and spec["required"]) and not (start and end):
                raise EdocError(f"{label}: 시작하는 날과 끝나는 날을 모두 적어 주세요.")
            value = [start or "", end or ""] if start or end else None
        elif kind == "link":
            value = _link(first, label)
        elif kind == "department":
            if first and not (first.isascii() and first.isdigit() and len(first) < 10):
                raise EdocError(f"{label}: 입력값을 확인해 주세요.")
            value = int(first) if first else None
            if value:
                parsed.departments.append(value)
        elif kind == "table":
            value = []
            for number, row in enumerate(_table_rows(spec, first), start=1):
                where = [
                    {**one, "label": f"{label} {number}행 {one['label']}"}
                    for one in spec["columns"]
                    if one["kind"] != "formula"
                ]
                cells = FormData({col: [cell] for col, cell in row.items()})
                value.append(
                    compute(spec["columns"], parse_values(where, cells, require=require).values)
                )
        else:
            try:
                values, people = flow_rules.parse_values([spec], data, require=require)
            except FlowError as error:
                raise EdocError(str(error)) from error
            value = values.get(key)
            if people:
                parsed.people.append((spec, sorted(people)))
        # 파일은 새로 올린 것까지 세어 flow_rules가 이미 검사했다.
        if require and kind != "file" and spec["required"] and value in (None, "", []):
            raise EdocError(f"'{label}'은(는) 필수 항목입니다.")
        if value not in (None, "", [], False):
            parsed.values[key] = value
    return parsed


def format_number(value: object) -> str:
    """천 단위 쉼표. 소수는 그대로 둔다."""
    text = str(value)
    whole, dot, rest = text.partition(".")
    return f"{int(whole):,}{dot}{rest}" if whole not in ("", "-", "-0") else text


def cell_text(spec: Mapping, value: object) -> str:
    """글로 풀 수 있는 값. 사람, 부서, 파일, 표는 부르는 쪽이 이름을 찾아 푼다."""
    if value in (None, ""):
        return ""
    kind = spec["result"] if spec["kind"] == "formula" else spec["kind"]
    if kind == "money":
        return f"{format_number(value)}원"
    if kind == "number":
        unit = spec.get("unit") or ""
        return f"{format_number(value)}{' ' + unit if unit else ''}"
    if kind == "period":
        return f"{value[0]} ~ {value[1]}"
    if kind == "multiselect":
        return ", ".join(value)
    if kind == "check":
        return "예" if value else "아니오"
    return str(value)


def compute(columns: Sequence[Mapping], row: Mapping) -> dict:
    """표 한 행의 계산 열을 왼쪽부터 채운다. 기안자가 보낸 값은 쓰지 않는다."""
    found = {key: value for key, value in row.items()}
    for column in columns:
        if column["kind"] == "formula":
            found.pop(column["key"], None)
            value = _formula(column, found)
            if value is not None:
                found[column["key"]] = value
    return found


def _formula(column: Mapping, row: Mapping) -> str | None:
    """셈할 값이 비었거나 0으로 나누면 비운다. 금액은 원 단위로, 숫자는 정한 자릿수로 반올림한다."""
    left = row.get(column["left"]) if column["left"] else None
    right = row.get(column["right"]) if column["right"] else column["constant"]
    if left in (None, "") or right in (None, ""):
        return None
    try:
        a, b = Decimal(left), Decimal(right)
        if column["op"] == "/" and b == 0:
            return None
        if column["op"] == "*":
            found = a * b
        elif column["op"] == "/":
            found = a / b
        else:
            found = a + b if column["op"] == "+" else a - b
        decimals = 0 if column["result"] == "money" else column["decimals"]
        found = found.quantize(Decimal(1).scaleb(-decimals), ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return format(found + 0, "f")  # -0을 0으로


def totals(spec: Mapping, rows: Sequence[Mapping]) -> dict[str, str]:
    """표의 숫자·금액·계산 열 합계."""
    found = {}
    for column in spec["columns"]:
        if column["kind"] in NUMERIC_KINDS:
            numbers = [Decimal(row[column["key"]]) for row in rows if row.get(column["key"])]
            found[column["key"]] = cell_text(column, format(sum(numbers, Decimal(0)), "f"))
    return found


def subtotals(spec: Mapping, rows: Sequence[Mapping]) -> list[tuple[str, list[int], dict]]:
    """첫 열의 값이 같은 행끼리의 부분합 [(이름, 행 순번, 합계)].

    떨어져 있어도 같은 값은 한 묶음이다. 선택 열이면 선택지 순서로, 아니면 처음 나온 순서로
    두고, 첫 열이 빈 행은 맨 뒤에 모은다. 묶음이 하나뿐이면 합계와 같으니 내지 않는다.
    """
    columns = spec["columns"]
    if (
        not spec.get("subtotal")
        or not columns
        or columns[0]["kind"] not in GROUP_KINDS
        or not any(one["kind"] in NUMERIC_KINDS for one in columns)
    ):
        return []
    first = columns[0]
    groups: dict[str, list[int]] = {}
    for at, row in enumerate(rows):
        groups.setdefault(row.get(first["key"]) or "", []).append(at)
    if len(groups) < 2:
        return []
    rank = {one: at for at, one in enumerate(first.get("options") or [])}
    order = sorted(groups, key=lambda one: (one == "", rank.get(one, len(rank))))
    return [
        (
            cell_text(first, name) or "(빈 값)",
            groups[name],
            totals(spec, [rows[i] for i in groups[name]]),
        )
        for name in order
    ]


# 결재선 ----------------------------------------------------------------------------------------


def clean_line(raw: object, definition: Mapping) -> list[dict]:
    """기안자가 보낸 결재선. 양식의 단계는 빠짐없이 같은 순서로 있어야 한다.

    양식 단계는 {key, people}, 기안자가 더한 단계는 {kind, people}이다.
    """
    steps = {step["key"]: step for step in definition["steps"]}
    if raw is None:
        raw = [{"key": key} for key in steps]
    if not isinstance(raw, list) or len(raw) > MAX_LINE:
        raise EdocError(f"결재선은 {MAX_LINE}단계까지입니다.")
    line, order = [], []
    for item in raw:
        if not isinstance(item, Mapping):
            raise EdocError("결재선의 형식이 맞지 않습니다.")
        people = _ids(item.get("people"))
        key = item.get("key")
        if key:
            step = steps.get(key) if isinstance(key, str) else None
            if step is None:
                raise EdocError("양식에 없는 결재 단계가 있습니다.", stale=True)
            order.append(key)
            # 고정 단계의 사람은 상신할 때 양식대로 다시 정한다. 화면이 보낸 값은 쓰지 않는다.
            line.append({"key": key, "people": people if step["assign"] == "pick" else []})
            kind = step["kind"]
        else:
            if not definition["allow_extra"]:
                raise EdocError("이 양식은 결재자를 더할 수 없습니다.")
            kind = item.get("kind")
            if kind not in STEP_KINDS:
                raise EdocError("결재선의 형식이 맞지 않습니다.")
            line.append({"kind": kind, "people": people})
        if kind == "approve" and len(people) > 1:
            raise EdocError("결재 단계에는 한 명만 지정합니다.")
    if order != list(steps):
        raise EdocError("양식에 정해진 결재 단계를 빼거나 순서를 바꿀 수 없습니다.")
    return line


@dataclass
class LineStep:
    kind: str
    people: list[int]


def arrange(steps: Sequence[LineStep]) -> list[LineStep]:
    """겹치는 사람을 정리한다(edoc_channel.md 5절).

    여러 결재 단계에 나오면 마지막 한 번만 남기고, 합의자와 겹치면 결재만 남긴다.
    """
    approvers = {one for step in steps if step.kind == "approve" for one in step.people}
    seen: set[int] = set()
    kept: list[LineStep] = []
    for step in reversed(steps):
        people = []
        for one in step.people:
            if one in seen or (step.kind == "agree" and one in approvers):
                continue
            people.append(one)
        seen |= set(people)
        if people:
            kept.append(LineStep(step.kind, people))
    return kept[::-1]


# 샘플 ------------------------------------------------------------------------------------------


def samples() -> list[dict]:
    """부서 안에서 끝나는 양식과 다른 부서가 처리하는 양식. 부서를 이어 가는 양식.

    연계 결재의 next_code는 edoc_forms.load_samples가 양식 번호로 바꾼다.
    """

    def item(number: int, kind: str, label: str, required: bool = True, **extra: object) -> dict:
        return {"key": f"f{number}", "kind": kind, "label": label, "required": required, **extra}

    agree = {
        "key": "s1",
        "kind": "agree",
        "assign": "pick",
        "label": "합의",
        "scope": "all",
        "optional": True,
    }
    head = {"key": "s2", "kind": "approve", "assign": "drafter_head", "label": "부서장"}
    return [
        {
            **empty_definition("일반 품의서", "품의"),
            "description": "부서 안에서 결재받는 품의",
            "allow_extra": True,
            "fields": [
                item(1, "markdown", "추진 배경"),
                item(2, "markdown", "주요 내용"),
                item(3, "period", "시행 기간", False),
            ],
            "steps": [head, agree],
        },
        {
            **empty_definition("구매요청서", "구매요청"),
            "description": "필요한 물품을 구매부서에 요청합니다.",
            "allow_extra": True,
            "fields": [
                item(
                    1,
                    "table",
                    "구매 품목",
                    help="금액은 수량에 추정 단가를 곱해 적어 주세요.",
                    columns=[
                        item(2, "text", "품목명"),
                        item(3, "text", "규격", False),
                        item(4, "number", "수량", unit="", min="1", max=None, decimals=0),
                        item(5, "money", "추정 단가"),
                        item(6, "money", "금액"),
                    ],
                ),
                item(7, "money", "총 추정 금액"),
                item(8, "date", "희망 납기일"),
                item(9, "markdown", "사용 목적"),
                item(10, "text", "예산 계정"),
            ],
            "steps": [agree, head],
            "handoff": {
                "kind": "next",
                "assign": "fixed",
                "departments": [],
                "pick_person": True,
                "next_code": "구매품의",
                "mapping": [
                    {"from": "f1", "to": "f1"},
                    {"from": "f7", "to": "f9"},
                    {"from": "f10", "to": "f10"},
                ],
            },
        },
        {
            **empty_definition("구매품의서", "구매품의"),
            "description": "구매부서가 업체와 금액을 정해 결재받습니다.",
            "allow_extra": True,
            "fields": [
                item(
                    1,
                    "table",
                    "구매 품목",
                    help="금액은 수량에 확정 단가를 곱해 적어 주세요.",
                    columns=[
                        item(2, "text", "품목명"),
                        item(3, "text", "규격", False),
                        item(4, "number", "수량", unit="", min="1", max=None, decimals=0),
                        item(5, "money", "확정 단가"),
                        item(6, "money", "금액"),
                    ],
                ),
                item(7, "text", "공급업체명"),
                item(8, "text", "사업자번호", False),
                item(9, "money", "총액"),
                item(10, "text", "예산 계정"),
                item(11, "markdown", "계약·납기 조건"),
                item(12, "file", "견적서"),
            ],
            "steps": [agree, head],
            "handoff": {
                "kind": "next",
                "assign": "fixed",
                "departments": [],
                "pick_person": True,
                "next_code": "지출",
                "mapping": [{"from": "f7", "to": "f1"}, {"from": "f9", "to": "f6"}],
            },
        },
        {
            **empty_definition("지출결의서", "지출"),
            "description": "비용 지급 승인",
            "allow_extra": True,
            "fields": [
                item(1, "text", "거래처"),
                item(
                    2,
                    "table",
                    "지급 내역",
                    columns=[
                        item(3, "text", "적요"),
                        item(4, "money", "공급가액"),
                        item(5, "money", "부가세", False),
                    ],
                ),
                item(6, "money", "총지급액"),
                item(7, "select", "지급 방법", options=["계좌이체", "법인카드", "현금"]),
                item(8, "date", "지급 예정일"),
                item(9, "file", "세금계산서·영수증"),
            ],
            "steps": [agree, head],
        },
        {
            **empty_definition("근태신청서", "근태"),
            "description": "휴가, 외출·조퇴, 출장을 신청합니다. 승인되면 인사부서가 접수합니다.",
            "allow_extra": True,
            "fields": [
                item(
                    1,
                    "select",
                    "구분",
                    options=[
                        "연차",
                        "오전 반차",
                        "오후 반차",
                        "병가",
                        "경조 휴가",
                        "공가",
                        "기타 휴가",
                        "외출",
                        "조퇴",
                        "지각",
                        "외근",
                        "출장",
                    ],
                ),
                item(2, "period", "기간", help="하루이면 시작과 끝을 같은 날로 적어 주세요."),
                item(
                    3,
                    "text",
                    "시간",
                    False,
                    help="외출·조퇴·지각·외근일 때만 적어 주세요. 예: 14:00~16:00",
                ),
                item(
                    4,
                    "number",
                    "사용 일수",
                    False,
                    help="휴가일 때만 휴일을 빼고 적어 주세요. 반차는 0.5일입니다.",
                    unit="일",
                    min="0.5",
                    max=None,
                    decimals=1,
                ),
                item(5, "markdown", "사유"),
                item(6, "text", "행선지", False, help="외근·출장일 때 적어 주세요."),
                item(7, "person", "업무 대행자", False, scope="department"),
                item(8, "text", "비상 연락처", False),
                item(
                    9,
                    "file",
                    "증빙 서류",
                    False,
                    help="진단서, 청첩장, 예비군 통지서처럼 증빙이 필요할 때 올려 주세요.",
                ),
            ],
            "steps": [head],
            "handoff": {
                "kind": "receive",
                "assign": "fixed",
                "departments": [],
                "pick_person": False,
            },
        },
        {
            **empty_definition("경력증명서 신청", "증명"),
            "description": "인사부서가 접수해 발급합니다. 발급한 파일은 올리지 않습니다.",
            "fields": [
                item(1, "select", "용도", options=["제출용", "금융기관", "비자", "기타"]),
                item(2, "text", "제출처", False),
                item(3, "number", "부수", unit="부", min="1", max="20", decimals=0),
                item(4, "select", "주민등록번호 뒷자리", options=["표기하지 않음", "표기함"]),
                item(5, "select", "받는 방법", options=["직접 수령", "메일", "등기우편"]),
            ],
            "steps": [],
            "self_complete": True,
            "handoff": {
                "kind": "receive",
                "assign": "fixed",
                "departments": [],
                "pick_person": False,
            },
        },
    ]
