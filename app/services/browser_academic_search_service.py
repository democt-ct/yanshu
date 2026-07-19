"""Best-effort browser adapters for public academic search pages.

The adapters deliberately do not authenticate, retain cookies, solve CAPTCHAs, or
attempt to bypass access controls.  A browser source is optional enrichment for
the structured metadata APIs and must never make an academic search fail.
"""

import asyncio
import hashlib
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

from app.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

_BROWSER_SEARCH_SEMAPHORE = asyncio.Semaphore(1)
_X_MOL_SEARCH_URL = "https://www.x-mol.com/paper/search?q={query}"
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


async def search_browser_academic_sources(
    query: str,
    *,
    source_ids: set[str],
    limit: int,
) -> list[BrowserSourceOutcome]:
    """Search enabled public browser sources without persisting browser state."""
    outcomes: list[BrowserSourceOutcome] = []
    if "x_mol" in source_ids and browser_search_enabled_for("x_mol"):
        try:
            outcome = await asyncio.wait_for(
                search_x_mol(query, limit=limit),
                timeout=settings.academic_browser_timeout_seconds + 1,
            )
        except TimeoutError:
            outcome = BrowserSourceOutcome("x_mol", "timeout", [])
        outcomes.append(outcome)
    return outcomes


async def search_x_mol(query: str, *, limit: int) -> BrowserSourceOutcome:
    """Extract public X-MOL search cards when Chromium is available.

    The selectors intentionally target article links only.  If X-MOL changes its
    markup, return an empty, failed source state instead of guessing at unrelated
    navigation content.
    """
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ImportError:
        logger.info("browser_academic_search_unavailable source=x_mol")
        return BrowserSourceOutcome("x_mol", "browser_unavailable", [])

    timeout_ms = max(1_000, int(settings.academic_browser_timeout_seconds * 1_000))
    search_url = _X_MOL_SEARCH_URL.format(query=quote_plus(query.strip()))
    try:
        async with _BROWSER_SEARCH_SEMAPHORE:
            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(headless=True)
                try:
                    context = await browser.new_context(
                        locale="zh-CN",
                        viewport={"width": 1440, "height": 1024},
                    )
                    page = await context.new_page()
                    await page.goto(search_url, wait_until="domcontentloaded", timeout=timeout_ms)
                    await _close_optional_modal(page)
                    if await _requires_login(page):
                        return BrowserSourceOutcome("x_mol", "login_required", [])
                    papers = await _extract_x_mol_papers(page, limit=limit)
                    return BrowserSourceOutcome("x_mol", "searched", papers)
                finally:
                    await browser.close()
    except PlaywrightTimeoutError:
        logger.info("browser_academic_search_timeout source=x_mol")
        return BrowserSourceOutcome("x_mol", "timeout", [])
    except Exception as exc:
        logger.warning("browser_academic_search_failed source=x_mol error=%s", exc)
        return BrowserSourceOutcome("x_mol", "failed", [])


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


async def _extract_x_mol_papers(page: Any, *, limit: int) -> list[dict[str, Any]]:
    """Extract article-link cards into the common academic-paper shape."""
    raw_cards = await page.locator(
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
    papers: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for card in raw_cards:
        title = str(card.get("title") or "").strip()
        url = str(card.get("url") or "").strip()
        if not title or not url or url in seen_urls:
            continue
        seen_urls.add(url)
        text = str(card.get("text") or "")
        abstract = text.replace(title, "", 1).strip()[:600]
        papers.append(
            {
                "source": "x_mol",
                "paper_id": hashlib.sha256(f"x_mol:{url}".encode()).hexdigest()[:32],
                "title": title,
                "authors": "",
                "abstract": abstract,
                "url": url,
                "published_date": str(card.get("published_date") or ""),
                "venue": "",
                "cited_by_count": 0,
                "external_source": True,
            }
        )
    return papers
