from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class Department(Base):
    __tablename__ = "department"

    id: Mapped[int] = mapped_column(primary_key=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("department.id"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    # 부서장. 그 소속의 팀원 중 한 명이다. user_department는 사용자를 저장할 때마다 다시 만들므로
    # 거기에 두면 사라진다.
    head_id: Mapped[int | None] = mapped_column(ForeignKey("user.id"))


class DepartmentReceiver(Base):
    """다른 부서에서 온 결재 문서를 받는 기본 접수자."""

    __tablename__ = "department_receiver"

    department_id: Mapped[int] = mapped_column(ForeignKey("department.id"), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True, index=True)


# 소통 채널을 보는 방식. 사람마다 고른다(user.talk_view, 비어 있으면 card).
TALK_VIEWS = {"card": "기본", "list": "리스트"}


class User(Base):
    __tablename__ = "user"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    auth_provider: Mapped[str] = mapped_column(String(20), default="local")
    external_id: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default="active")
    # 비어 있으면 초기 PIN 상태다. 시스템 관리자만 쓴다.
    pin_hash: Mapped[str | None] = mapped_column(String(255))
    pin_failed_count: Mapped[int] = mapped_column(Integer, default=0)
    pin_locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 올리면 이 사람의 다른 기기 세션이 모두 끊긴다. 비밀번호 변경, 모든 기기에서 로그아웃.
    session_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # 소통 채널을 보는 방식: 비어 있으면 기본(글 카드), "list"면 한 줄 목록.
    # 채널 화면 오른쪽 위에서 고른다.
    talk_view: Mapped[str | None] = mapped_column(String(10))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # 요청마다 current_user가 정한다. 저장하지 않으며 기본값은 관리 권한 없음이다.
    admin_mode = False
    # 화면 상단에 보여 줄 주 소속 이름. 요청마다 current_user가 채운다.
    department_name = ""

    @property
    def is_active(self) -> bool:
        return self.status == "active"


class UserDepartment(Base):
    __tablename__ = "user_department"

    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), primary_key=True)
    department_id: Mapped[int] = mapped_column(
        ForeignKey("department.id"), primary_key=True, index=True
    )
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
