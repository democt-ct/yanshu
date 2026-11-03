"""图形验证码服务：纯 SVG 生成（零第三方依赖），Redis 一次性存储。

- 验证码 4 位（去除易混淆字符 0/O/1/I/l），忽略大小写；
- captcha_id 为 UUID，验证码答案存 Redis（TTL 5 分钟），校验后立即删除（一次性）；
- Redis 不可用时降级为进程内字典（单实例部署可接受，多实例需共享存储）；
- SVG 输出：字符随机旋转/偏移 + 干扰线 + 噪点圆点，无外部图片依赖。
"""

import logging
import secrets
import time
import uuid
from typing import Any

import redis as redis_sync

from app.config import get_settings

logger = logging.getLogger(__name__)

CAPTCHA_TTL_SECONDS = 300
CAPTCHA_LENGTH = 4
# 去除易混淆字符
_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"

# Redis 不可用时的进程内兜底：{captcha_id: (答案小写, 过期时间戳)}
_memory_store: dict[str, tuple[str, float]] = {}
_MEMORY_MAX = 1000

_SVG_WIDTH = 120
_SVG_HEIGHT = 40

# 验证码专用**同步** Redis 客户端（None=未初始化，False=确认不可用）。
# 历史教训：此前复用 cache_service 的异步客户端并以同步方式调用 setex/get，
# 返回的协程从未被 await——写入静默丢失、校验永远失败；只要缓存客户端
# 连接过（跑过一次搜索），全站验证码即 100% 失效。同步调用点必须配同步客户端。
_sync_redis: redis_sync.Redis | None | bool = None


def _get_sync_client() -> redis_sync.Redis | None:
    """惰性创建并连通验证码专用同步客户端；失败记 False 不再重试。"""
    global _sync_redis
    if _sync_redis is False:
        return None
    if _sync_redis is None:
        try:
            client = redis_sync.Redis.from_url(
                get_settings().redis_url,
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            client.ping()
            _sync_redis = client
        except Exception as exc:
            logger.warning("验证码 Redis 连接失败，降级进程内存储: %s", exc)
            _sync_redis = False
            return None
    return _sync_redis


def _get_redis() -> redis_sync.Redis | None:
    """验证码存储用的 Redis 客户端；不可用时返回 None（调用方走进程内存兜底）。

    保留历史函数名：tests/test_auth.py 通过 monkeypatch 本函数注入 None。
    """
    return _get_sync_client()



def _memory_get(key: str) -> str | None:
    now = time.time()
    value = _memory_store.get(key)
    if value is None:
        return None
    answer, expires = value
    if expires < now:
        _memory_store.pop(key, None)
        return None
    return answer


def _memory_set(key: str, answer: str) -> None:
    # 防止降级模式下无限增长
    if len(_memory_store) >= _MEMORY_MAX:
        expired = [k for k, (_, exp) in _memory_store.items() if exp < time.time()]
        for k in expired:
            _memory_store.pop(k, None)
        if len(_memory_store) >= _MEMORY_MAX:
            _memory_store.pop(next(iter(_memory_store)))
    _memory_store[key] = (answer, time.time() + CAPTCHA_TTL_SECONDS)


def _memory_delete(key: str) -> None:
    _memory_store.pop(key, None)


def _random_char() -> str:
    return secrets.choice(_ALPHABET)


def _char_svg(ch: str, x: float, rng: Any) -> str:
    """单个字符的 SVG：随机字号/旋转/垂直偏移/灰度。"""
    size = rng.randint(20, 26)
    dy = rng.randint(-4, 4)
    rotate = rng.randint(-25, 25)
    gray = rng.randint(20, 110)
    return (
        f'<text x="{x}" y="{_SVG_HEIGHT // 2 + dy}" '
        f'font-family="monospace" font-size="{size}" font-weight="bold" '
        f'fill="rgb({gray},{gray},{gray})" '
        f'transform="rotate({rotate} {x} {_SVG_HEIGHT // 2})">{ch}</text>'
    )


def _render_svg(code: str) -> str:
    """渲染验证码 SVG：字符 + 干扰线 + 噪点。"""
    import random

    rng = random.Random(secrets.randbits(64))
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_SVG_WIDTH}" '
        f'height="{_SVG_HEIGHT}" viewBox="0 0 {_SVG_WIDTH} {_SVG_HEIGHT}">'
        f'<rect width="100%" height="100%" fill="#f8f9fa"/>'
    ]
    # 干扰线
    for _ in range(4):
        x1, y1 = rng.randint(0, _SVG_WIDTH), rng.randint(0, _SVG_HEIGHT)
        x2, y2 = rng.randint(0, _SVG_WIDTH), rng.randint(0, _SVG_HEIGHT)
        color = rng.choice(["#adb5bd", "#6c757d", "#ced4da"])
        parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
            f'stroke="{color}" stroke-width="1"/>'
        )
    # 字符（等距排布 + 随机抖动）
    slot = _SVG_WIDTH / (CAPTCHA_LENGTH + 1)
    for i, ch in enumerate(code):
        parts.append(_char_svg(ch, slot * (i + 1) + rng.randint(-6, 6), rng))
    # 噪点
    for _ in range(30):
        cx, cy = rng.randint(0, _SVG_WIDTH), rng.randint(0, _SVG_HEIGHT)
        parts.append(
            f'<circle cx="{cx}" cy="{cy}" r="1" fill="#adb5bd" opacity="0.6"/>'
        )
    parts.append("</svg>")
    return "".join(parts)


def generate_captcha() -> tuple[str, str]:
    """生成验证码，返回 (captcha_id, svg)。答案存 Redis，5 分钟有效。"""
    code = "".join(_random_char() for _ in range(CAPTCHA_LENGTH))
    captcha_id = uuid.uuid4().hex
    redis = _get_redis()
    try:
        key = f"captcha:{captcha_id}"
        if redis is not None:
            redis.setex(key, CAPTCHA_TTL_SECONDS, code)
        else:
            _memory_set(key, code)
    except Exception:
        logger.warning("验证码写入 Redis 失败，降级进程内存储")
        _memory_set(f"captcha:{captcha_id}", code)
    return captcha_id, _render_svg(code)


def verify_captcha(captcha_id: str | None, answer: str | None) -> bool:
    """校验验证码：忽略大小写，无论对错一律作废（防重放）。"""
    # 评测/自动化豁免开关：显式配置后跳过校验（仅限本地与评测环境开启）。
    if get_settings().login_captcha_disabled:
        return True
    if not captcha_id or not answer:
        return False
    key = f"captcha:{captcha_id}"
    expected: str | None = None
    redis = _get_redis()
    try:
        if redis is not None:
            expected = redis.get(key)
            if expected is not None:
                redis.delete(key)
        if expected is None:
            expected = _memory_get(key)
            if expected is not None:
                _memory_delete(key)
    except Exception:
        expected = _memory_get(key)
        if expected is not None:
            _memory_delete(key)
    if expected is None:
        return False
    return str(expected).strip().lower() == answer.strip().lower()
