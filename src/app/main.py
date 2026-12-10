import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlencode, urlsplit

import uvicorn
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import Depends, FastAPI, Request, Response, status
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import DEV_SECRET_KEY, get_settings
from app.core.db import engine
from app.core.deps import LoginRequired
from app.core.security import verify_csrf
from app.core.sessions import ClockTolerantSessionMiddleware
from app.core.templating import APP_DIR
from app.routers import (
    admin_groups,
    alerts,
    approvals,
    attachments,
    audit,
    auth,
    documents,
    edoc,
    edoc_admin,
    events,
    flows,
    health,
    mail,
    org,
    pages,
    polls,
    posts,
    schedule,
    search,
    spaces,
    suggest,
    tasks,
    work,
)
from app.services import push
from app.services.login import safe_next
from app.services.push_worker import worker
from app.services.realtime import hub
from app.services.storage import ensure_bucket
from app.services.work import screens

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    settings = get_settings()
    if not settings.debug and settings.secret_key == DEV_SECRET_KEY:
        raise RuntimeError("운영에서는 BARO_SECRET_KEY를 설정해야 합니다.")
    if not settings.debug and settings.admin_email and not settings.admin_password:
        raise RuntimeError("BARO_ADMIN_EMAIL을 쓰려면 BARO_ADMIN_PASSWORD를 설정해야 합니다.")
    if problem := push.config_problem():
        raise RuntimeError(problem)
    # 업무 화면 정의가 틀렸으면 시작하지 않는다.
    screens()
    try:
        await ensure_bucket()
    except (BotoCoreError, ClientError) as error:
        logger.warning("파일 저장소를 확인하지 못했습니다: %s", error)
    hub.on_push = worker.wake
    hub.start()
    worker.start()
    yield
    await worker.stop()
    await hub.stop()
    await engine.dispose()


class CachedStaticFiles(StaticFiles):
    """주소에 버전이 들어가므로 브라우저가 다시 묻지 않게 한다."""

    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response


def login_url(target: str) -> str:
    target = safe_next(target)
    return "/login" if target == "/" else f"/login?{urlencode({'next': target})}"


async def login_required(request: Request, _: LoginRequired) -> Response:
    """로그인한 뒤 보던 화면으로 돌아가게 한다. 화면이 아닌 요청(SSE 등)은 주소를 넘기지 않는다."""
    if request.headers.get("HX-Request"):
        current = urlsplit(request.headers.get("HX-Current-URL", ""))
        page = current.path + (f"?{current.query}" if current.query else "")
        return Response(headers={"HX-Redirect": login_url(page)})
    wants_page = request.method == "GET" and "text/html" in request.headers.get("accept", "")
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(login_url(target if wants_page else "/"), status.HTTP_303_SEE_OTHER)


def create_app() -> FastAPI:
    settings = get_settings()
    application = FastAPI(
        title="바로채널",
        lifespan=lifespan,
        dependencies=[Depends(verify_csrf)],
        docs_url="/docs" if settings.debug else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.debug else None,
    )
    application.add_middleware(
        ClockTolerantSessionMiddleware,
        secret_key=settings.secret_key,
        session_cookie="baro_session",
        max_age=settings.session_max_age_seconds,
        same_site="lax",
        https_only=bool(settings.secure_cookies),
    )
    application.add_exception_handler(LoginRequired, login_required)
    application.mount("/static", CachedStaticFiles(directory=APP_DIR / "static"), name="static")

    @application.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> FileResponse:
        # 링크 태그를 읽지 않는 브라우저와 도구가 주소 뿌리에서 찾는다.
        return FileResponse(APP_DIR / "static/brand/favicon.ico", media_type="image/x-icon")

    for module in (
        health,
        auth,
        pages,
        org,
        admin_groups,
        spaces,
        posts,
        approvals,
        polls,
        documents,
        work,
        flows,
        tasks,
        schedule,
        search,
        audit,
        attachments,
        events,
        alerts,
        mail,
        suggest,
        edoc,
        edoc_admin,
    ):
        application.include_router(module.router)
    application.include_router(edoc_admin.admin_router)
    application.include_router(work.hook_router)
    return application


app = create_app()


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
        timeout_graceful_shutdown=5,
        # 기본 5초면 잠시 멈췄다 누를 때마다 연결을 새로 맺는다.
        timeout_keep_alive=65,
    )
