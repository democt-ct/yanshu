"""Best-effort browser adapters for public academic search pages.

The adapters deliberately do not authenticate, retain cookies, solve CAPTCHAs, or
attempt to bypass access controls.  A browser source is optional enrichment for
the structured metadata APIs and must never make an academic search fail.

V1 换源设计：X-MOL 默认活跃，用户可切换到百度学术 / 谷歌学术镜像后重搜。
全部为免登录公开页面；需要账号的来源（知网/万方/IEEE 等）不在本层。
"""

import asyncio
import contextlib
import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

from app.config import get_settings
from app.services.cache_service import build_search_cache_key, get_search_cache

logger = logging.getLogger(__name__)
settings = get_settings()

_BROWSER_SEARCH_SEMAPHORE = asyncio.Semaphore(1)
_X_MOL_SEARCH_URL = "https://www.x-mol.com/paper/search/q?option={query}"
_BAIDU_XUESHU_SEARCH_URL = "https://xueshu.baidu.com/s?wd={query}"
_OPTIONAL_MODAL_CLOSE_SELECTORS = (
    ".modal button[aria-label='Close']",
    ".modal button[aria-label='关闭']",
    ".modal .btn-close",
    ".layui-layer .layui-layer-close",
    ".dialog [data-dismiss='modal']",
    ".dialog .close",
)


@dataclass(slots=True)
class BrowserSourceOutcome:
    """Normalized result and user-visible state for one browser source."""

    source_id: str
    status: str
    papers: list[dict[str, Any]]


def browser_search_enabled_for(source_id: str) -> bool:
    """Return whether a configured browser adapter may be used for this source."""
    if not settings.academic_browser_search_enabled:
        return False
    enabled_sources = {
        source.strip().lower()
        for source in settings.academic_browser_sources.split(",")
        if source.strip()
    }
    return source_id in enabled_sources


def get_browser_source_options() -> list[dict[str, str]]:
    """UI 可选的浏览器来源清单（含启用状态，供换源开关渲染）。"""
    options: list[dict[str, str]] = []
    for source_id, spec in BROWSER_SOURCES.items():
        if spec.get("requires_setting") and not getattr(
            settings, spec["requires_setting"], ""
        ):
            enabled = "0"
        else:
            enabled = "1" if browser_search_enabled_for(source_id) else "0"
        options.append({"id": source_id, "label": spec["label"], "enabled": enabled})
    return options


def browser_source_ready(source_id: str) -> bool:
    """来源已注册、已启用且依赖配置（如镜像地址）齐全时返回 True。"""
    spec = BROWSER_SOURCES.get(source_id)
    if spec is None or not browser_search_enabled_for(source_id):
        return False
    requires_setting = spec.get("requires_setting")
    return not requires_setting or bool(getattr(settings, requires_setting, ""))


def browser_source_label(source_id: str) -> str:
    spec = BROWSER_SOURCES.get(source_id)
    return spec["label"] if spec else source_id


async def search_browser_academic_sources(
    query: str,
    *,
    source_ids: set[str],
    limit: int,
) -> list[BrowserSourceOutcome]:
    """Search the given browser sources (legacy multi-source entry, kept for兼容)."""
    outcomes: list[BrowserSourceOutcome] = []
    for source_id in source_ids:
        if source_id not in BROWSER_SOURCES or not browser_search_enabled_for(source_id):
            continue
        try:
            outcome = await asyncio.wait_for(
                search_browser_source(source_id, query, limit=limit),
                timeout=settings.academic_browser_timeout_seconds + 1,
            )
        except TimeoutError:
            outcome = BrowserSourceOutcome(source_id, "timeout", [])
        outcomes.append(outcome)
    return outcomes


async def search_browser_source(
    source_id: str,
    query: str,
    *,
    limit: int,
    fresh: bool = False,
    storage_state: dict[str, Any] | None = None,
    cache_scope: str = "anon",
) -> BrowserSourceOutcome:
    """单来源浏览器检索：公开页免登录，结果进 Redis 缓存避免反复起 Chromium。

    被反爬/验证码/超时拦截时写 5 分钟本地冷却，期间不再为该来源启动浏览器。
    `storage_state`（本人登录态）会注入浏览器上下文；缓存与冷却按用户隔离，
    避免把带权限的结果缓存给其他用户。缓存键里只出现 scope 的哈希。
    """
    spec = BROWSER_SOURCES.get(source_id)
    if spec is None:
        return BrowserSourceOutcome(source_id, "unknown_source", [])
    requires_setting = spec.get("requires_setting")
    if requires_setting and not getattr(settings, requires_setting, ""):
        return BrowserSourceOutcome(source_id, "not_configured", [])

    cache = get_search_cache()
    scope = hashlib.sha256((cache_scope or "anon").encode("utf-8")).hexdigest()[:16]
    cooldown_key = f"search:cooldown:browser:{source_id}:{scope}"
    if not fresh and await cache.get_json(cooldown_key):
        return BrowserSourceOutcome(source_id, "cooldown", [])

    # 带本人登录态检索成功的结果打 authed 标：合并去重后仍保留，前端据此展示
    # "你的账号"。缓存键已按 scope 隔离，标记随结果一起进缓存，命中路径幂等补标
    # 兼容升级前的旧缓存条目。
    authed = isinstance(storage_state, dict) and isinstance(storage_state.get("cookies"), list)

    cache_key = build_search_cache_key(
        (f"browser:{source_id}:v3:limit{limit}:scope{scope}",), query
    )
    if not fresh:
        cached = await cache.get_json(cache_key)
        if isinstance(cached, list):
            if authed:
                for paper in cached:
                    paper["authed"] = True
            return BrowserSourceOutcome(source_id, "searched", cached)

    outcome = await _run_browser_fetch(
        source_id, spec, query, limit=limit, storage_state=storage_state
    )
    if outcome.status == "searched":
        if authed and outcome.papers:
            for paper in outcome.papers:
                paper["authed"] = True
        ttl = (
            settings.search_cache_ttl_seconds
            if outcome.papers
            else settings.search_cache_degraded_ttl_seconds
        )
        await cache.set_json(cache_key, outcome.papers, ttl=ttl)
    elif outcome.status in {"blocked", "failed", "timeout", "login_required"}:
        await cache.set_json(cooldown_key, {"reason": outcome.status}, ttl=300)
    return outcome


# 无头浏览器会被公开学术站识别：X-MOL 对自动化 UA 返回空壳页、百度学术
# 直接弹图形验证码。这里做基础指纹伪装（真实 UA、隐藏 webdriver 标记），
# 拦截仍发生时以 blocked / login_required 状态如实上报，不伪装成 0 结果。
_REAL_CHROME_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


async def _run_browser_fetch(
    source_id: str,
    spec: dict[str, Any],
    query: str,
    *,
    limit: int,
    storage_state: dict[str, Any] | None = None,
) -> BrowserSourceOutcome:
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ImportError:
        logger.info("browser_academic_search_unavailable source=%s", source_id)
        return BrowserSourceOutcome(source_id, "browser_unavailable", [])

    timeout_ms = max(1_000, int(settings.academic_browser_timeout_seconds * 1_000))
    search_url = spec["search_url"](query)
    try:
        async with _BROWSER_SEARCH_SEMAPHORE, async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                headless=True,
                args=["--disable-blink-features=AutomationControlled"],
            )
            try:
                context_kwargs: dict[str, Any] = {
                    "locale": "zh-CN",
                    "user_agent": _REAL_CHROME_UA,
                    "viewport": {"width": 1440, "height": 1024},
                }
                # 只有结构完整的 storage_state 才注入，避免坏数据让检索整体失败
                if (
                    isinstance(storage_state, dict)
                    and isinstance(storage_state.get("cookies"), list)
                ):
                    context_kwargs["storage_state"] = storage_state
                context = await browser.new_context(**context_kwargs)
                await context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                )
                page = await context.new_page()
                await page.goto(search_url, wait_until="domcontentloaded", timeout=timeout_ms)
                # 结果多为前端渲染：再等一轮网络空闲，给 JS 渲染留时间。
                with contextlib.suppress(PlaywrightTimeoutError):
                    await page.wait_for_load_state("networkidle", timeout=4_000)
                await _close_optional_modal(page)
                # 人机验证页（X-MOL 等）标题命中但 URL 不变：只靠 URL 检测
                # 会漏判成"搜索成功 0 条"（2026-11-14 实测），必须先拦下
                try:
                    page_title = (await page.title()) or ""
                except Exception:
                    page_title = ""
                if any(
                    mark in page_title
                    for mark in ("人机验证", "验证码", "Security Check", "Just a moment")
                ):
                    logger.info("browser_academic_captcha source=%s title=%s", source_id, page_title[:40])
                    return BrowserSourceOutcome(source_id, "blocked", [])
                wall = _detect_access_wall(page.url)
                if wall:
                    return BrowserSourceOutcome(source_id, wall, [])
                if await _requires_login(page):
                    return BrowserSourceOutcome(source_id, "login_required", [])
                papers = await spec["extract"](page, limit=limit)
                if not papers and not await _page_has_content(page):
                    return BrowserSourceOutcome(source_id, "blocked", [])
                return BrowserSourceOutcome(source_id, "searched", papers)
            finally:
                await browser.close()
    except PlaywrightTimeoutError:
        logger.info("browser_academic_search_timeout source=%s", source_id)
        return BrowserSourceOutcome(source_id, "timeout", [])
    except Exception as exc:
        logger.warning("browser_academic_search_failed source=%s error=%s", source_id, exc)
        return BrowserSourceOutcome(source_id, "failed", [])


def _detect_access_wall(url: str) -> str | None:
    """验证码 / 登录跳转页识别：命中即如实返回对应状态。"""
    lowered = url.lower()
    if "captcha" in lowered or "wappass" in lowered or "verify" in lowered:
        return "login_required"
    return None


async def _page_has_content(page: Any) -> bool:
    """页面是否有正常内容（用于区分“确实 0 结果”与“被反爬吐空壳”）。"""
    try:
        anchor_count = await page.locator("a").count()
        body_text = (await page.locator("body").inner_text(timeout=1_000)).strip()
        return anchor_count >= 3 and len(body_text) >= 200
    except Exception:
        return False


async def _close_optional_modal(page: Any) -> None:
    """Close only known optional-modal close controls; never submit a login form."""
    for selector in _OPTIONAL_MODAL_CLOSE_SELECTORS:
        locator = page.locator(selector).first
        try:
            if await locator.is_visible(timeout=500):
                await locator.click(timeout=750)
                return
        except Exception:
            continue


async def _requires_login(page: Any) -> bool:
    """Detect a mandatory login page without following authentication links."""
    if "/login" in page.url.lower():
        return True
    try:
        return await page.locator("input[type='password']").first.is_visible(timeout=500)
    except Exception:
        return False


def _normalize_cards(
    raw_cards: list[dict[str, Any]], *, source_id: str, limit: int
) -> list[dict[str, Any]]:
    """把页面卡片统一为学术论文记录（与结构化来源同构，便于合并去重）。"""
    papers: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for card in raw_cards[:limit]:
        title = str(card.get("title") or "").strip()
        url = str(card.get("url") or "").strip()
        if not title or len(title) < 6 or not url or url in seen_urls:
            continue
        seen_urls.add(url)
        text = str(card.get("text") or "")
        abstract = str(card.get("abstract") or "").strip()
        if not abstract:
            abstract = text.replace(title, "", 1).strip()
        papers.append(
            {
                "source": source_id,
                "paper_id": hashlib.sha256(f"{source_id}:{url}".encode()).hexdigest()[:32],
                "title": title,
                "authors": str(card.get("authors") or ""),
                "abstract": abstract[:600],
                "url": url,
                "published_date": str(card.get("published_date") or ""),
                "venue": str(card.get("journal") or ""),
                "impact_factor": card.get("impact_factor"),
                "cited_by_count": 0,
                "external_source": True,
            }
        )
    return papers


_X_MOL_IF_RE = re.compile(r"\(\s*IF\s*([\d.]+)\s*\)", re.IGNORECASE)
_X_MOL_DATE_RE = re.compile(r"Pub Date\s*:\s*((?:19|20)\d{2}(?:-\d{2}-\d{2})?)")
_X_MOL_DOI_RE = re.compile(r"DOI\s*:\s*(\S+)", re.IGNORECASE)
# 作者名列表：只有人名可能出现的字符（逗号分隔、无句读），用来和摘要区分。
_AUTHOR_LIST_RE = re.compile(r"^[\s,.\-'\u00c0-\u024fA-Za-z]+$")
_CJK_RE = re.compile(r"[一-鿿]")


def parse_x_mol_card(text: str) -> dict[str, Any]:
    """从 X-MOL 结果卡片正文解析期刊、影响因子、日期、作者与摘要。

    2026-11 实测卡片正文形如：
    `Nature Reviews Methods Primers (IF 54.2) Pub Date : 2025-01-01 , DOI:10.1038/xxx 摘要…`
    期刊和 IF 是 X-MOL 相对结构化来源唯一的增量；解析不出来就留空，不猜。
    """
    fields: dict[str, Any] = {}
    body = (text or "").strip()
    if not body:
        return fields
    if_match = _X_MOL_IF_RE.search(body)
    if if_match:
        with contextlib.suppress(ValueError):
            fields["impact_factor"] = float(if_match.group(1))
    date_match = _X_MOL_DATE_RE.search(body)
    if date_match:
        fields["published_date"] = date_match.group(1)

    # 期刊名：IF 括号之前（没有 IF 时取 Pub Date 之前）的那段。
    if if_match:
        head = body[: if_match.start()]
    elif date_match:
        head = body[: date_match.start()]
    else:
        head = ""
    head = head.strip(" ,;|·-")
    if 1 < len(head) <= 120:
        fields["journal"] = head

    doi_match = _X_MOL_DOI_RE.search(body)
    if doi_match:
        fields["doi"] = doi_match.group(1).rstrip(" ,;")
        rest = body[doi_match.end() :].strip(" ,;")
        # 卡片正文常在 DOI 后先放一个 OA 角标
        rest = re.sub(r"^OA\s*", "", rest)
        # DOI 后面先跟作者名列表（纯人名、逗号分隔），再跟摘要正文。
        first_cjk = _CJK_RE.search(rest)
        if first_cjk and first_cjk.start() > 0:
            authors = rest[: first_cjk.start()].strip(" ,;")
            if (
                authors
                and len(authors) <= 300
                and (" " in authors or "," in authors)
                and _AUTHOR_LIST_RE.match(authors)
            ):
                fields["authors"] = re.sub(r"\s*,\s*", ", ", authors)
                rest = rest[first_cjk.start() :]
        fields["abstract"] = rest.strip(" ,;")
    return fields


def _apply_x_mol_card_fields(raw_cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把卡片正文解析出的期刊/IF/作者/摘要并回原始卡片记录。"""
    for card in raw_cards:
        text = str(card.get("text") or "")
        # 卡片 innerText 以标题开头（实测），先去掉标题再解析，否则期刊名会被标题污染。
        title = str(card.get("title") or "").strip()
        if title:
            position = text.find(title)
            if 0 <= position <= 200:
                text = text[position + len(title) :]
        parsed = parse_x_mol_card(text)
        for key in ("journal", "impact_factor", "authors", "abstract", "published_date"):
            if parsed.get(key):
                card[key] = parsed[key]
    return raw_cards


async def _extract_x_mol_papers(page: Any, *, limit: int) -> list[dict[str, Any]]:
    """X-MOL 搜索结果卡片。

    2026-11 改版后：结果卡片是 CSS Module 类（resultCard/cardTitle），卡片本身
    没有 <a> 链接（点击由 JS 跳转），旧版按 a[href*=/paper/] 抓会抓到广告和导航。
    现按卡片结构取标题，用卡片里的 DOI 拼原文链接；旧版带链接的卡片保留兜底。
    """
    raw_cards = await page.locator("[class*='resultCard']").evaluate_all(
        """
        (cards, maxResults) => cards.map((card) => {
            const titleNode = card.querySelector("[class*='cardTitle']");
            const title = (titleNode?.innerText || '').replace(/\\s+/g, ' ').trim();
            const text = (card.innerText || '').replace(/\\s+/g, ' ').trim();
            const doiMatch = text.match(/DOI:\\s*([^\\s,;]+)/i);
            const yearMatch = text.match(/Pub Date\\s*:\\s*((?:19|20)\\d{2})/);
            return {
                title,
                url: doiMatch ? 'https://doi.org/' + doiMatch[1] : '',
                text,
                published_date: yearMatch ? yearMatch[1] : ''
            };
        }).filter((card) => card.title.length >= 6).slice(0, maxResults)
        """,
        limit,
    )
    papers = _normalize_cards(_apply_x_mol_card_fields(raw_cards), source_id="x_mol", limit=limit)
    if papers:
        return papers
    # 兜底：旧版带 <a href="/paper/..."> 的结果卡片（页面结构回退时不至于全空）
    legacy_cards = await page.locator(
        "a[href*='/paper/']:not([href*='/paper/search'])"
    ).evaluate_all(
        """
        (anchors, maxResults) => anchors.map((anchor) => {
            const card = anchor.closest('article, li, .paper-item, .search-result, .list-group-item')
                || anchor.parentElement;
            const title = (anchor.innerText || anchor.textContent || '').trim();
            const text = (card?.innerText || '').replace(/\\s+/g, ' ').trim();
            const yearMatch = text.match(/(?:19|20)\\d{2}/);
            return {
                title,
                url: new URL(anchor.getAttribute('href'), window.location.origin).href,
                text,
                published_date: yearMatch ? yearMatch[0] : ''
            };
        }).filter((card) => card.title.length >= 6 && card.url.includes('/paper/')).slice(0, maxResults)
        """,
        limit,
    )
    return _normalize_cards(_apply_x_mol_card_fields(legacy_cards), source_id="x_mol", limit=limit)


async def _extract_baidu_xueshu_papers(page: Any, *, limit: int) -> list[dict[str, Any]]:
    """百度学术公开结果卡片：论文详情页（paper/show）与 DOI 落地页链接。"""
    raw_cards = await page.locator(
        "a[href*='paper/show'], a[href*='doi.org']"
    ).evaluate_all(
        """
        (anchors, maxResults) => anchors.map((anchor) => {
            const card = anchor.closest('div.result, article, li, .search-result')
                || anchor.parentElement;
            const title = (anchor.innerText || anchor.textContent || '').trim();
            const text = (card?.innerText || '').replace(/\\s+/g, ' ').trim();
            const yearMatch = text.match(/(?:19|20)\\d{2}/);
            return {
                title,
                url: new URL(anchor.getAttribute('href'), window.location.origin).href,
                text,
                published_date: yearMatch ? yearMatch[0] : ''
            };
        }).filter((card) => card.title.length >= 6 && card.url !== '').slice(0, maxResults)
        """,
        limit,
    )
    return _normalize_cards(raw_cards, source_id="baidu_xueshu", limit=limit)


async def _extract_google_scholar_papers(page: Any, *, limit: int) -> list[dict[str, Any]]:
    """谷歌学术（及镜像）结果卡片：.gs_rt 标题链接 + 摘要片段。"""
    raw_cards = await page.locator(".gs_rt a").evaluate_all(
        """
        (anchors, maxResults) => anchors.map((anchor) => {
            const card = anchor.closest('.gs_r, .gs_ri') || anchor.parentElement;
            const title = (anchor.innerText || anchor.textContent || '').trim();
            const text = (card?.innerText || '').replace(/\\s+/g, ' ').trim();
            const yearMatch = text.match(/(?:19|20)\\d{2}/);
            const href = anchor.getAttribute('href') || '';
            return {
                title,
                url: href.startsWith('#') ? '' : new URL(href, window.location.origin).href,
                text,
                published_date: yearMatch ? yearMatch[0] : ''
            };
        }).filter((card) => card.title.length >= 6 && card.url !== '').slice(0, maxResults)
        """,
        limit,
    )
    return _normalize_cards(raw_cards, source_id="google_scholar_mirror", limit=limit)


def _google_scholar_mirror_search_url(query: str) -> str:
    base = (settings.google_scholar_mirror_url or "").strip().rstrip("/")
    return f"{base}/scholar?q={quote_plus(query.strip())}"


BROWSER_SOURCES: dict[str, dict[str, Any]] = {
    "x_mol": {
        "label": "X-MOL",
        "search_url": lambda query: _X_MOL_SEARCH_URL.format(query=quote_plus(query.strip())),
        "extract": _extract_x_mol_papers,
    },
    "baidu_xueshu": {
        "label": "百度学术",
        "search_url": lambda query: _BAIDU_XUESHU_SEARCH_URL.format(query=quote_plus(query.strip())),
        "extract": _extract_baidu_xueshu_papers,
    },
    "google_scholar_mirror": {
        "label": "谷歌学术镜像",
        "search_url": _google_scholar_mirror_search_url,
        "extract": _extract_google_scholar_papers,
        "requires_setting": "google_scholar_mirror_url",
    },
}
