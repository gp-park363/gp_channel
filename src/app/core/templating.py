from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from app.core.config import get_settings
from app.core.security import csrf_token
from app.models import CHANNEL_TYPES, TALK_VIEWS
from app.services import push
from app.services.admin import is_system_admin

APP_DIR = Path(__file__).resolve().parent.parent
LOCAL_TZ = ZoneInfo("Asia/Seoul")

templates = Jinja2Templates(directory=APP_DIR / "templates")


def format_time(value: datetime | None) -> str:
    return value.astimezone(LOCAL_TZ).strftime("%m-%d %H:%M") if value else ""


def format_date(value: datetime | None) -> str:
    return value.astimezone(LOCAL_TZ).strftime("%Y-%m-%d") if value else ""


def format_size(size: int) -> str:
    if size < 1024 * 1024:
        return f"{max(size // 1024, 1)}KB"
    return f"{size / 1024 / 1024:.1f}MB"


def asset(path: str) -> str:
    """파일이 바뀌면 주소도 바뀌게 해서 오래 캐시해도 새 파일을 받게 한다."""
    version = int((APP_DIR / "static" / path).stat().st_mtime)
    return f"/static/{path}?v={version}"


templates.env.filters["time"] = format_time
templates.env.filters["date"] = format_date
templates.env.filters["filesize"] = format_size
templates.env.globals["CHANNEL_TYPES"] = CHANNEL_TYPES
templates.env.globals["TALK_VIEWS"] = TALK_VIEWS
templates.env.globals["csrf_token"] = csrf_token
templates.env.globals["asset"] = asset
templates.env.globals["is_system_admin"] = is_system_admin
templates.env.globals["push_enabled"] = push.enabled
templates.env.globals["push_public_key"] = push.public_key
templates.env.globals["company_name"] = get_settings().company_name
# 첨부 한도. 화면이 미리 걸러 주는 용도이고, 서버가 다시 검사한다.
templates.env.globals["UPLOAD"] = {
    "max_files": get_settings().max_files_per_post,
    "max_mb": get_settings().max_upload_mb,
    "extensions": ",".join(sorted(get_settings().allowed_extensions)),
}


def render_text(name: str, **context: object) -> str:
    """요청 객체 없이 조각을 만든다. SSE 전송도 같은 템플릿을 쓴다."""
    return templates.env.get_template(name).render(**context)


def fragment(name: str, **context: object) -> HTMLResponse:
    return HTMLResponse(render_text(name, **context))
