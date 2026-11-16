"""检索精排服务：用交叉编码器对候选分块二次排序（SiliconFlow rerank API）。

设计：向量检索取较大候选池（如 top-15），经 rerank 精排后截断到上下文名额
（如 top-6），把"检索到了但排名靠后"的黄金条目顶进最终上下文。

外部精排不可用时不再静默吞掉失败：

- 模块级单例记录健康状态（连续失败次数、最近错误、成功/失败时间、冷却截止），
  ``get_rerank_health()`` 返回快照，供观测与排障读取；
- 硬失败（HTTP 401/402/403：密钥无效、余额不足、无权限）立即进入
  ``RAG_RERANK_HARD_COOLDOWN_S`` 长冷却；超时/网络/429/5xx 等瞬时失败连续
  ``3`` 次后进入 ``RAG_RERANK_TRANSIENT_COOLDOWN_S`` 短冷却。冷却期内不再发
  外部 HTTP 请求，直接走本地兜底，避免每次检索都白发一次必败请求；
- 降级状态通过调用方传入的 ``status`` 字典外传（``rerank_degraded`` /
  ``rerank_cooldown``），供上层用户提示与 qa_runs 观测；
- 本地兜底只对含技术 token（ASCII 缩写/型号/数字，如 NH1、YOLOv8、COCO、
  mAP@0.5）的查询生效，按 query token 在分块内容/标题里的命中加权排序；
  纯自然语言（含纯中文）问题保持原顺序，避免把语义排序打乱。
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import get_settings
from app.services.http_client import get_async_client

logger = logging.getLogger(__name__)
settings = get_settings()

# 截断输入文档，避免超模型上下文限制
MAX_DOC_CHARS = 2000

# 硬失败状态码：密钥无效 / 余额不足 / 无权限，重试没有意义，立即进入长冷却
_HARD_FAILURE_STATUS_CODES = frozenset({401, 402, 403})
# 连续瞬时失败达到该次数后进入短冷却
_TRANSIENT_FAILURE_COOLDOWN_THRESHOLD = 3

# ---------------------------------------------------------------------------
# 精排健康状态（模块级单例）
#
# 只记录可安全外传的信息：异常类型名、HTTP 状态码和简短原因分类。
# 绝不保存 API Key、请求头或供应商响应正文，避免密钥/正文进入观测数据。
# ---------------------------------------------------------------------------
_health: dict[str, Any] = {
    "consecutive_failures": 0,
    "total_successes": 0,
    "total_failures": 0,
    "last_error": None,
    "last_success_at": None,
    "last_failure_at": None,
    "cooldown_until_ts": 0.0,
    "cooldown_until": None,
    "cooldown_reason": None,
}


def _now() -> float:
    """当前时间戳（秒）；独立函数便于测试替换。"""
    return time.time()


def _iso(ts: float | None) -> str | None:
    """把时间戳转成 UTC ISO 字符串；None/0 返回 None。"""
    if not ts:
        return None
    return datetime.fromtimestamp(ts, tz=UTC).isoformat(timespec="seconds")


def _setting_bool(name: str, default: bool) -> bool:
    """读取布尔配置；测试替换 settings 时安全回退。"""
    value = getattr(settings, name, default)
    return value if isinstance(value, bool) else default


def _setting_float(name: str, default: float) -> float:
    """读取非负浮点配置；测试替换 settings 时安全回退。"""
    value = getattr(settings, name, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        return default
    return float(value)


def _start_cooldown(cooldown_s: float, reason: str, now: float) -> bool:
    """进入冷却期；配置为 0 表示不冷却。返回是否真正进入冷却。"""
    if cooldown_s <= 0:
        return False
    _health["cooldown_until_ts"] = now + cooldown_s
    _health["cooldown_until"] = _iso(now + cooldown_s)
    _health["cooldown_reason"] = reason
    return True


def _cooldown_remaining_s() -> float:
    """剩余冷却秒数；冷却已过期时顺手清掉截止时间。"""
    until = _health.get("cooldown_until_ts") or 0.0
    remaining = float(until) - _now()
    if remaining <= 0:
        if until:
            _health["cooldown_until_ts"] = 0.0
            _health["cooldown_until"] = None
        return 0.0
    return remaining


def _classify_failure(exc: BaseException) -> tuple[str, int | None]:
    """把异常分类为 hard（立即长冷却）或 transient（累计后短冷却）。"""
    status_code: int | None = None
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
    if status_code in _HARD_FAILURE_STATUS_CODES:
        return "hard", status_code
    return "transient", status_code


def _short_error_reason(exc: BaseException) -> str:
    """给异常一个不含供应商正文的简短原因标签。"""
    status_code: int | None = None
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
    if status_code is not None:
        return f"HTTP {status_code}"
    if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
        return "timeout"
    if isinstance(exc, (httpx.ConnectError, ConnectionError)):
        return "connection_error"
    if isinstance(exc, httpx.HTTPError):
        return "http_error"
    return "unexpected_error"


def _record_success() -> None:
    """记录一次成功：清零连续失败并解除冷却。"""
    now = _now()
    _health["consecutive_failures"] = 0
    _health["total_successes"] += 1
    _health["last_success_at"] = _iso(now)
    if _health.get("cooldown_until_ts"):
        _health["cooldown_until_ts"] = 0.0
        _health["cooldown_until"] = None
        _health["cooldown_reason"] = None


def _record_failure(exc: BaseException) -> bool:
    """记录一次失败，必要时进入冷却；返回本次是否进入冷却。"""
    kind, status_code = _classify_failure(exc)
    now = _now()
    _health["consecutive_failures"] += 1
    _health["total_failures"] += 1
    _health["last_failure_at"] = _iso(now)
    _health["last_error"] = {
        "type": type(exc).__name__,
        "status_code": status_code,
        "reason": _short_error_reason(exc),
    }
    if kind == "hard":
        cooldown_s = _setting_float("rag_rerank_hard_cooldown_s", 600.0)
        entered = _start_cooldown(cooldown_s, "hard", now)
        logger.error(
            "rerank 硬失败（type=%s status=%s），%s",
            type(exc).__name__,
            status_code,
            f"进入 {cooldown_s:.0f} 秒冷却，后续检索走本地兜底" if entered else "未配置冷却",
        )
        return entered
    if _health["consecutive_failures"] >= _TRANSIENT_FAILURE_COOLDOWN_THRESHOLD:
        cooldown_s = _setting_float("rag_rerank_transient_cooldown_s", 60.0)
        entered = _start_cooldown(cooldown_s, "transient", now)
        logger.error(
            "rerank 连续失败 %d 次（type=%s status=%s），%s",
            _health["consecutive_failures"],
            type(exc).__name__,
            status_code,
            f"进入 {cooldown_s:.0f} 秒冷却" if entered else "未配置冷却",
        )
        return entered
    return False


def reset_rerank_health() -> None:
    """重置精排健康状态（自动化测试与人工运维恢复用）。"""
    _health.update(
        {
            "consecutive_failures": 0,
            "total_successes": 0,
            "total_failures": 0,
            "last_error": None,
            "last_success_at": None,
            "last_failure_at": None,
            "cooldown_until_ts": 0.0,
            "cooldown_until": None,
            "cooldown_reason": None,
        }
    )


def get_rerank_health() -> dict[str, Any]:
    """返回精排健康状态快照（可直接写入观测/诊断接口）。

    state 取值：
        - ``ok``：最近一次外部精排成功（或从未失败）；
        - ``degraded``：有连续失败但尚未进入冷却；
        - ``cooldown``：正在冷却期，外部调用被跳过。
    """
    remaining = _cooldown_remaining_s()
    consecutive = int(_health["consecutive_failures"])
    if remaining > 0:
        state = "cooldown"
    elif consecutive > 0:
        state = "degraded"
    else:
        state = "ok"
    last_error = _health.get("last_error")
    return {
        "state": state,
        "consecutive_failures": consecutive,
        "total_successes": int(_health["total_successes"]),
        "total_failures": int(_health["total_failures"]),
        "last_error": dict(last_error) if isinstance(last_error, dict) else None,
        "last_success_at": _health.get("last_success_at"),
        "last_failure_at": _health.get("last_failure_at"),
        "cooldown_until": _health.get("cooldown_until") if remaining > 0 else None,
        "cooldown_remaining_s": round(remaining, 1),
        "cooldown_reason": _health.get("cooldown_reason") if remaining > 0 else None,
        "external_enabled": _setting_bool("rag_rerank_enabled", True),
        "local_fallback_enabled": _setting_bool("rag_local_rerank_enabled", True),
    }


def _mark_rerank_degraded(
    status: dict[str, Any] | None, *, in_cooldown: bool
) -> None:
    """把精排降级状态写进调用方字典（供用户提示与 qa_runs 观测）。"""
    if not isinstance(status, dict):
        return
    status["rerank_degraded"] = True
    if in_cooldown:
        status["rerank_cooldown"] = True


# ---------------------------------------------------------------------------
# 本地兜底重排（外部精排不可用时）
#
# 只认"技术 token"：含数字（NH1、YOLOv8、mAP@0.5）、全大写缩写（COCO、API）、
# 混合大小写（mAP、ResNet）或特殊符号的 ASCII 串。纯中文/普通英文自然语言
# 查询没有命中时原序返回，避免用词面规则把语义排序打乱。
# ---------------------------------------------------------------------------
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@+\-/:]*")
_TECH_SYMBOLS = frozenset("@_+/:")
_LOCAL_RERANK_TITLE_WEIGHT = 2.0
_LOCAL_RERANK_MAX_HITS_PER_TOKEN = 3


def _is_technical_token(token: str) -> bool:
    """判断 ASCII 候选串是否属于技术 token（型号/缩写/数字/指标符号）。"""
    if not token or not any(ch.isalnum() for ch in token):
        return False
    if any(ch.isdigit() for ch in token):
        return True
    if len(token) >= 2 and token.isupper():
        return True
    if any(ch in _TECH_SYMBOLS for ch in token):
        return True
    # 混合大小写缩写：mAP、ResNet、iPhone 等（去掉首字母后仍有大写）
    return any(ch.isupper() for ch in token[1:])


def _technical_query_tokens(query: str) -> list[str]:
    """提取查询中的技术 token（去重、保持出现顺序）。"""
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _ASCII_TOKEN_RE.finditer(query or ""):
        raw = match.group(0).rstrip(".:/")
        if not _is_technical_token(raw):
            continue
        lowered = raw.lower()
        if lowered in seen:
            continue
        seen.add(lowered)
        tokens.append(raw)
    return tokens


def _chunk_content(chunk: Any) -> str:
    content = getattr(chunk, "content", None)
    return content if isinstance(content, str) else ""


def _chunk_title(chunk: Any) -> str:
    """取分块标题：优先 chunk_metadata['doc_title']，其次 title 属性。"""
    metadata = getattr(chunk, "chunk_metadata", None)
    if isinstance(metadata, dict):
        title = metadata.get("doc_title")
        if isinstance(title, str) and title:
            return title
    title = getattr(chunk, "title", None)
    return title if isinstance(title, str) else ""


def _local_lexical_rerank(query: str, chunks: list[Any], top_n: int) -> list[Any]:
    """本地词面兜底重排（纯函数、确定性，不修改条目对象）。

    仅当查询含技术 token 时按命中加权排序（标题命中权重更高）；
    否则保持原顺序。任何异常都回退为原顺序前 top_n 条，绝不影响主链路。
    """
    items = list(chunks)
    if not items:
        return []
    try:
        limit = max(1, min(int(top_n), len(items)))
    except (TypeError, ValueError):
        limit = len(items)
    try:
        tokens = _technical_query_tokens(query)
        if not tokens:
            return items[:limit]
        scored: list[tuple[float, int, Any]] = []
        for index, chunk in enumerate(items):
            content = _chunk_content(chunk).lower()
            title = _chunk_title(chunk).lower()
            score = 0.0
            for token in tokens:
                needle = token.lower()
                content_hits = min(
                    content.count(needle), _LOCAL_RERANK_MAX_HITS_PER_TOKEN
                )
                title_hits = min(title.count(needle), _LOCAL_RERANK_MAX_HITS_PER_TOKEN)
                score += content_hits + title_hits * _LOCAL_RERANK_TITLE_WEIGHT
            scored.append((score, index, chunk))
        # 稳定排序：分数相同按原顺序，结果确定可复现
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [chunk for _, _, chunk in scored[:limit]]
    except Exception:
        logger.warning("本地兜底重排异常，保持原顺序", exc_info=True)
        return items[:limit]


def _local_rerank_fallback(query: str, chunks: list[Any], top_n: int) -> list[Any]:
    """外部精排不可用时的统一出口：按开关决定本地词面重排或原顺序截断。"""
    if _setting_bool("rag_local_rerank_enabled", True):
        return _local_lexical_rerank(query, chunks, top_n)
    return list(chunks)[: max(1, min(int(top_n), len(chunks)))]


def _log_rerank_failure(
    exc: BaseException, query: str, *, in_cooldown: bool
) -> None:
    """记录可定位的失败日志（异常类型/状态码；不输出密钥与响应正文）。"""
    prefix = "rerank 失败（已进入冷却）" if in_cooldown else "rerank 失败（已降级）"
    if isinstance(exc, httpx.HTTPStatusError):
        logger.error(
            "%s: type=%s status=%s query=%s",
            prefix,
            type(exc).__name__,
            exc.response.status_code,
            query[:60],
        )
    elif isinstance(
        exc, (httpx.TimeoutException, TimeoutError, httpx.ConnectError, httpx.NetworkError)
    ):
        logger.warning("%s: type=%s query=%s", prefix, type(exc).__name__, query[:60])
    else:
        logger.warning(
            "%s: type=%s query=%s", prefix, type(exc).__name__, query[:60], exc_info=True
        )


async def rerank_chunks(
    query: str,
    chunks: list[Any],
    *,
    top_n: int,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    status: dict[str, Any] | None = None,
) -> list[Any]:
    """用交叉编码器精排候选分块，返回前 top_n 条。

    失败（含冷却期跳过）时不再静默吞掉：写入 ``status["rerank_degraded"]=True``
    （冷却期另加 ``status["rerank_cooldown"]=True``），并按配置走本地词面兜底。
    成功时不改动 status（避免多查询变体并发时把别的失败标记覆盖掉）。

    Args:
        query: 检索查询。
        chunks: 候选分块（DocumentChunk / WikiPage 等，按原顺序传入）。
        top_n: 最终保留条数。
        model / base_url / api_key: 可选覆盖配置。
        status: 可选输出字典，供上层观测降级状态。

    Returns:
        精排后的前 top_n 条（失败时为本地兜底/原顺序前 top_n 条）。
    """
    if not chunks:
        return []
    top_n = max(1, min(top_n, len(chunks)))
    status_dict = status if isinstance(status, dict) else None

    # 外部精排总开关关闭：不发请求，仍可按配置走本地兜底（调用方通常已提前
    # 判断开关，这里兼容直接调用场景，行为确定且不产生外部流量）。
    if not _setting_bool("rag_rerank_enabled", True):
        logger.debug("rerank 已关闭，走本地兜底: query=%s", query[:60])
        return _local_rerank_fallback(query, chunks, top_n)

    cooldown_remaining = _cooldown_remaining_s()
    if cooldown_remaining > 0:
        _mark_rerank_degraded(status_dict, in_cooldown=True)
        logger.debug(
            "rerank 处于冷却期（剩余 %.0f 秒），跳过外部调用: query=%s",
            cooldown_remaining,
            query[:60],
        )
        return _local_rerank_fallback(query, chunks, top_n)

    try:
        client = get_async_client()
        # 优先用独立的 rerank 配置（embedding 切本地模型后 rerank 仍走外部服务）；
        # 未配置时回退 embedding 接入配置，保持旧部署兼容
        base_url = (
            base_url
            or settings.rag_rerank_base_url
            or settings.embedding_base_url
            or ""
        )
        url = f"{base_url.rstrip('/')}/rerank"
        key = (
            api_key
            or settings.rag_rerank_api_key
            or settings.embedding_api_key
            or settings.llm_api_key
        )
        response = await client.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            json={
                "model": model or settings.rag_rerank_model,
                "query": query,
                "documents": [(chunk.content or "")[:MAX_DOC_CHARS] for chunk in chunks],
                "top_n": len(chunks),
            },
            timeout=30.0,
        )
        response.raise_for_status()
        results = sorted(
            response.json().get("results", []),
            key=lambda item: float(item.get("relevance_score", 0.0)),
            reverse=True,
        )
        ranked = [
            chunks[int(item["index"])]
            for item in results
            if 0 <= int(item["index"]) < len(chunks)
        ]
        _record_success()
        return ranked[:top_n] or chunks[:top_n]
    except Exception as exc:
        entered_cooldown = _record_failure(exc)
        in_cooldown = entered_cooldown or _cooldown_remaining_s() > 0
        _mark_rerank_degraded(status_dict, in_cooldown=in_cooldown)
        _log_rerank_failure(exc, query, in_cooldown=in_cooldown)
        return _local_rerank_fallback(query, chunks, top_n)
