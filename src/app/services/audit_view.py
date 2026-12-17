"""감사 로그를 사람이 읽는 말로 바꾼다. 로그에는 번호만 있으므로 이름은 보여 줄 때 찾는다."""

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    SUGGEST_RESULTS,
    SUGGEST_STATUSES,
    Approval,
    AuditLog,
    Channel,
    Department,
    Edoc,
    EdocForm,
    Post,
    User,
    WorkspaceGroup,
)
from app.models.approval import REVIEW_LABELS

ACTION_LABELS = {
    "admin.pin_change": "PIN 변경",
    "admin.pin_failure": "PIN 틀림",
    "admin.pin_locked": "PIN 잠김",
    "admin.pin_reset": "PIN 초기화",
    "admin.pin_success": "관리자 모드 시작",
    "approval.submit": "상신",
    "approval.approve": "승인",
    "approval.reject": "반려",
    "approval.cancel": "승인 취소",
    "approval.withdraw": "기안 취소",
    "approval.discard": "폐기",
    "approval.receive": "수신 접수",
    "approval.review": "검토",
    "approval.publish": "소통 채널 게시",
    "approval.dispatch": "발신",
    "approval.line_change": "승인선 변경",
    "attachment.delete": "첨부 삭제",
    "channel.create": "채널 생성",
    "channel.move": "채널 순서 변경",
    "channel.update": "채널 설정 변경",
    "channel.dispatch_target": "발신 대상 변경",
    "department.create": "소속 추가",
    "department.update": "소속 변경",
    "department.roles": "부서장·접수자 변경",
    "edoc.form_publish": "결재 양식 발행",
    "edoc.form_active": "결재 양식 사용·중지",
    "edoc.form_delete": "결재 양식 삭제",
    "edoc.manager_add": "결재 관리자 지정",
    "edoc.manager_remove": "결재 관리자 해제",
    "edoc.submit": "결재 상신",
    "edoc.approve": "결재 승인",
    "edoc.agree": "결재 합의",
    "edoc.reject": "결재 반려",
    "edoc.withdraw": "결재 회수",
    "edoc.replace": "결재자 교체",
    "edoc.send": "결재 문서 전달",
    "edoc.accept": "결재 문서 접수",
    "edoc.transfer": "결재 문서 담당자 변경",
    "edoc.return": "결재 문서 반송",
    "edoc.finish": "결재 문서 처리 완료",
    "edoc.end": "결재 문서 전달 종료",
    "flow.publish": "워크플로우 발행",
    "flow.assignees": "워크플로우 담당자 변경",
    "flow.approval_target": "결재 연계 변경",
    "flow.submit": "제출",
    "flow.complete": "단계 완료",
    "flow.return": "보완 요청",
    "flow.reject": "워크플로우 반려",
    "flow.cancel": "처리 취소",
    "flow.withdraw": "회수",
    "flow.discard": "워크플로우 폐기",
    "flow.reassign": "담당자 변경",
    "flow.note": "추가 내용",
    "flow.approval": "결재 올리기",
    "task.create": "할 일 올리기",
    "task.start": "할 일 시작",
    "task.request": "완료 요청",
    "task.complete": "할 일 완료",
    "task.return": "완료 요청 되돌림",
    "task.reopen": "할 일 다시 열기",
    "task.cancel": "할 일 취소",
    "task.restore": "할 일 되살리기",
    "task.assignees": "할 일 담당자 변경",
    "task.owner": "할 일 책임자 변경",
    "task.move": "할 일 옮기기",
    "task.due": "할 일 기한 변경",
    "task.start_date": "할 일 시작일 변경",
    "task.approval": "할 일 결재 올리기",
    "event.create": "일정 올리기",
    "event.edit": "일정 고치기",
    "event.cancel": "일정 취소",
    "task.approval_target": "할 일 결재 연계 변경",
    "group.create": "그룹 생성",
    "group.move": "그룹 순서 변경",
    "group.type_move": "채널 유형 순서 변경",
    "group.update": "그룹 이름 변경",
    "group.archive": "그룹 보관",
    "group.unarchive": "그룹 보관 해제",
    "group.manager_add": "그룹 관리자 지정",
    "group.manager_remove": "그룹 관리자 해제",
    "mention.ack": "읽음 확인",
    "mention.reconfirm": "재확인 요청",
    "permission.change": "권한 변경",
    "post.delete": "글 삭제",
    "mail.recall": "메일 발송 취소",
    "suggest.status": "건의 상태 변경",
    "suggest.member_add": "건의 인원 추가",
    "suggest.member_remove": "건의 인원 빼기",
    "suggest.manager_add": "건의 관리자 지정",
    "suggest.manager_remove": "건의 관리자 해제",
    "system.seed": "샘플 데이터 생성",
    "user.create": "사용자 등록",
    "user.update": "사용자 변경",
    "user.password_reset": "비밀번호 초기화",
    # work.submit~work.share는 v2까지 남은 기록을 보여주려고 둔다.
    "work.submit": "업무 등록",
    "work.update": "업무 수정",
    "work.action": "업무 처리",
    "work.share": "업무 공유",
    "work.api": "업무 API 호출",
    "work.message": "업무 메시지",
    "work.webhook_issue": "훅 키 발급",
    "work.webhook_revoke": "훅 끄기",
    "work.command_create": "명령어 등록",
    "work.command_update": "명령어 수정",
    "work.command_archive": "명령어 보관",
    "work.command_restore": "명령어 다시 사용",
}

# 화면의 종류 선택. 값은 action 앞부분이다.
ACTION_GROUPS: dict[str, tuple[str, tuple[str, ...]]] = {
    "permission.": ("권한 변경", ("permission.",)),
    "edoc.": ("결재", ("edoc.",)),
    "approval.": ("결재 채널", ("approval.",)),
    "mention.": ("읽음 확인", ("mention.",)),
    "post.": ("글·첨부 삭제", ("post.", "attachment.")),
    "channel.": ("채널 설정", ("channel.",)),
    "work.": ("업무", ("work.",)),
    "flow.": ("워크플로우", ("flow.",)),
    "task.": ("할 일·일정", ("task.", "event.")),
    "mail.": ("메일", ("mail.",)),
    "group.": ("그룹", ("group.",)),
    "org.": ("조직", ("user.", "department.")),
    "admin.": ("관리자", ("admin.", "system.")),
}

TARGET_LABELS = {
    "approval": "결재",
    "edoc": "결재 문서",
    "edoc_form": "결재 양식",
    "flow": "워크플로우",
    "post": "글",
    "channel": "채널",
    "group": "그룹",
    "user": "사용자",
    "department": "소속",
    "system": "시스템",
}

# 상세 항목 이름과, 값이 번호일 때 가리키는 대상.
FIELDS: dict[str, tuple[str, str | None]] = {
    "user_id": ("사용자", "user"),
    "owner_id": ("책임자", "user"),
    "head_id": ("부서장", "user"),
    "receivers": ("접수자", "user"),
    "old_user_id": ("바꾸기 전", "user"),
    "active": ("사용", None),
    "step_kind": ("종류", None),
    "parent_post_id": ("상위 할 일", "post"),
    "canceled_below": ("함께 취소한 하위 할 일", "post"),
    "by_upper_owner": ("상위 할 일의 책임자가 변경", None),
    "assignee_ids": ("담당자", "user"),
    "due": ("기한", None),
    "start": ("시작일", None),
    "starts_at": ("시작", None),
    "ends_at": ("끝", None),
    "location": ("장소", None),
    "note": ("의견", None),
    "by_manager": ("그룹 관리자가 변경", None),
    "user_ids": ("사용자", "user"),
    "approvers": ("승인자", "user"),
    "reviewers": ("검토자", "user"),
    "references": ("참조자", "user"),
    "line_changed": ("결재선 직접 수정", None),
    "blocked": ("비활성 승인자", "user"),
    "sent_by": ("보낸 사람", "user"),
    "department_id": ("소속", "department"),
    "departments": ("소속", "department"),
    "parent_id": ("상위 소속", "department"),
    "channel_id": ("채널", "channel"),
    "target_channel_id": ("받는 채널", "channel"),
    "post_id": ("글", "post"),
    "received_post_id": ("받은 글", "post"),
    "received_approval_id": ("받은 결재", "approval"),
    "subject": ("대상", None),
    "name": ("이름", None),
    "email": ("이메일", None),
    "status": ("상태", None),
    "type": ("종류", None),
    "step_no": ("단계", None),
    "comment": ("의견", None),
    "reason": ("사유", None),
    "via": ("경로", None),
    "send_type": ("발신 방식", None),
    "auto_send": ("자동 발신", None),
    "pin_limit": ("고정 글 수", None),
    "sort_order": ("순서", None),
    "direction": ("방향", None),
    "users": ("사용자 수", None),
    "read": ("읽기", None),
    "write": ("쓰기", None),
    "reply_read": ("답글 읽기", None),
    "reply_write": ("답글 쓰기", None),
    "step": ("단계", None),
    "label": ("처리", None),
    "decision": ("중간 확정", None),
    "return_to": ("돌려보낸 단계", None),
    "locked": ("작성 내용 잠금", None),
    "round": ("회차", None),
    "version": ("버전", None),
    "reply_id": ("답글", None),
    "approval_id": ("결재", "approval"),
    "before": ("변경 전", None),
    "after": ("변경 후", None),
    "result": ("완료 결과", None),
}

VALUE_LABELS = {
    "allow": "허용",
    "up": "위로",
    "down": "아래로",
    "deny": "거부",
    "active": "사용",
    "inactive": "비활성",
    "excel": "엑셀 일괄 등록",
    "manual": "직접",
    "auto": "자동",
    "talk": "대화",
    "vote": "투표",
    "doc": "문서",
    "approval": "결재",
    "work": "업무",
    "flow": "워크플로우",
    "task": "할 일",
    "todo": "할 일",
    "doing": "진행 중",
    "review": "완료 요청",
    "done": "완료",
    "canceled": "취소",
    "finish": "마무리",
    "continue": "다음 단계로",
    **{key: label for key, label in SUGGEST_STATUSES.items() if key != "done"},
    **SUGGEST_RESULTS,
    **REVIEW_LABELS,
}

MODELS: dict[str, tuple[type, Any]] = {
    "user": (User, User.name),
    "department": (Department, Department.name),
    "channel": (Channel, Channel.name),
    "group": (WorkspaceGroup, WorkspaceGroup.name),
    "approval": (Approval, Approval.title),
    "post": (Post, Post.title),
    # 문서 제목은 관리자에게도 보이지 않으므로 문서번호로 보여 준다(edoc_channel.md 7절).
    "edoc": (Edoc, Edoc.number),
    "edoc_form": (EdocForm, EdocForm.name),
}

# 변경 전후가 번호 목록인 기록. 승인선은 승인자 번호를 순서대로 담는다.
LIST_KINDS = {
    "approval.line_change": "user",
    "flow.assignees": "user",
    "flow.reassign": "user",
    "task.assignees": "user",
    "task.owner": "user",
    "task.approval_target": "channel",
}


def action_label(action: str) -> str:
    return ACTION_LABELS.get(action, action)


def _numbers(value: object) -> list[int]:
    if isinstance(value, bool):
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, int) and not isinstance(item, bool)]
    return []


def _subject(value: object) -> tuple[str, int] | None:
    if isinstance(value, str) and ":" in value:
        kind, _, number = value.partition(":")
        if kind in ("user", "department") and number.isdigit():
            return kind, int(number)
    return None


class Names:
    """번호를 이름으로 바꾼다. 한 화면에 필요한 번호를 모아 종류마다 한 번만 조회한다."""

    def __init__(self) -> None:
        self.wanted: dict[str, set[int]] = {}
        self.found: dict[str, dict[int, str]] = {}

    def want(self, kind: str | None, value: object) -> None:
        if kind in MODELS:
            self.wanted.setdefault(kind, set()).update(_numbers(value))

    def want_detail(self, log: AuditLog) -> None:
        self.want(log.target_type, log.target_id)
        for key, value in (log.detail or {}).items():
            kind = FIELDS.get(key, ("", None))[1]
            self.want(kind, value)
            if subject := _subject(value):
                self.want(*subject)
            if key in ("before", "after"):
                if isinstance(value, dict):
                    for inner, inner_value in value.items():
                        self.want(FIELDS.get(inner, ("", None))[1], inner_value)
                else:
                    self.want(LIST_KINDS.get(log.action), value)

    async def load(self, session: AsyncSession) -> "Names":
        for kind, ids in self.wanted.items():
            model, column = MODELS[kind]
            key = Edoc.post_id if kind == "edoc" else model.id
            query = select(key, column).where(key.in_(ids))
            if kind == "post":
                # 메일과 결재 문서의 제목은 관리자에게도 보이지 않는다. 번호만 남긴다.
                query = (
                    select(
                        Post.id, case((Channel.type.in_(("mail", "edoc")), None), else_=Post.title)
                    )
                    .join(Channel, Channel.id == Post.channel_id)
                    .where(Post.id.in_(ids))
                )
            rows = await session.execute(query)
            self.found[kind] = {number: name or "" for number, name in rows}
        return self

    def name(self, kind: str | None, number: int) -> str:
        label = TARGET_LABELS.get(kind or "", "")
        found = self.found.get(kind or "", {}).get(number)
        if found:
            return f"{found} (#{number})"
        if kind in MODELS and number not in self.found.get(kind, {}):
            return f"{label} #{number} (없음)"
        return f"{label} #{number}".strip()

    def target(self, log: AuditLog) -> str:
        if log.target_type == "system":
            return "시스템"
        name = self.name(log.target_type, log.target_id)
        label = TARGET_LABELS.get(log.target_type, log.target_type)
        return name if name.startswith(label) else f"{label} · {name}"


def _plain(value: object) -> str:
    if value is None:
        return "없음"
    if isinstance(value, bool):
        return "예" if value else "아니오"
    if isinstance(value, str):
        return VALUE_LABELS.get(value, value) or "(빈 값)"
    if isinstance(value, list) and all(isinstance(item, str | int) for item in value):
        return ", ".join(_plain(item) for item in value) or "없음"
    return json.dumps(value, ensure_ascii=False)


def format_value(names: Names, key: str, value: object, kind: str | None = None) -> str:
    kind = kind or FIELDS.get(key, ("", None))[1]
    if subject := _subject(value):
        return f"{TARGET_LABELS[subject[0]]} {names.name(*subject)}"
    if (
        kind is not None
        and (numbers := _numbers(value))
        and len(numbers) == (len(value) if isinstance(value, list) else 1)
    ):
        return ", ".join(names.name(kind, number) for number in numbers)
    return _plain(value)


@dataclass(frozen=True)
class Change:
    label: str
    before: str
    after: str
    changed: bool


@dataclass(frozen=True)
class Detail:
    fields: list[tuple[str, str]]
    changes: list[Change]
    raw: str


def describe(names: Names, log: AuditLog) -> Detail:
    detail = dict(log.detail or {})
    before, after = detail.pop("before", None), detail.pop("after", None)
    has_change = "before" in (log.detail or {}) or "after" in (log.detail or {})
    fields = [
        (FIELDS.get(key, (key, None))[0], format_value(names, key, value))
        for key, value in detail.items()
    ]
    changes: list[Change] = []
    if isinstance(before, dict) or isinstance(after, dict):
        old, new = before or {}, after or {}
        for key in dict.fromkeys([*old, *new]):
            left = format_value(names, key, old.get(key)) if key in old else "없음"
            right = format_value(names, key, new.get(key)) if key in new else "없음"
            changes.append(Change(FIELDS.get(key, (key, None))[0], left, right, left != right))
    elif has_change:
        kind = LIST_KINDS.get(log.action)
        left = format_value(names, "before", before, kind)
        right = format_value(names, "after", after, kind)
        changes.append(Change("값", left, right, left != right))
    raw = json.dumps(log.detail or {}, ensure_ascii=False, indent=2)
    return Detail(fields, changes, raw)


async def names_for(session: AsyncSession, logs: Iterable[AuditLog], full: bool) -> Names:
    names = Names()
    for log in logs:
        if full:
            names.want_detail(log)
        else:
            names.want(log.target_type, log.target_id)
    return await names.load(session)
