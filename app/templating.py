"""Jinja2 模板引擎单例与全局上下文。"""

from datetime import datetime

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import get_settings
from app.constants import DIRECTION_ICONS, DIRECTION_LABELS

settings = get_settings()


def direction_label(value: str | None) -> str:
    """将研究方向值转换为用户友好的中文标签。"""
    if not value:
        return ""
    return DIRECTION_LABELS.get(value, value)


def _now() -> datetime:
    """返回当前 UTC 时间，供模板使用。"""
    return datetime.utcnow()


def global_context(request: Request) -> dict:
    """注入所有模板共享的全局变量。"""
    return {
        "app_name": settings.app_name,
        "request": request,
        "direction_labels": DIRECTION_LABELS,
        "direction_icons": DIRECTION_ICONS,
        "direction_label": direction_label,
        "now": _now,
    }


templates = Jinja2Templates(
    directory="app/templates",
    context_processors=[global_context],
)
templates.env.globals["direction_label"] = direction_label
templates.env.globals["direction_labels"] = DIRECTION_LABELS
templates.env.globals["direction_icons"] = DIRECTION_ICONS
templates.env.globals["now"] = _now
templates.env.auto_reload = settings.debug
