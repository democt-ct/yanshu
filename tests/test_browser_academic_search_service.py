from app.services.browser_academic_search_service import (
    _close_optional_modal,
    _extract_x_mol_papers,
    _requires_login,
    parse_x_mol_card,
)


class _FakeLocator:
    def __init__(self, *, visible: bool = False, cards: list[dict] | None = None):
        self.visible = visible
        self.cards = cards or []
        self.clicked = False

    @property
    def first(self):
        return self

    async def is_visible(self, timeout: int):
        return self.visible

    async def click(self, timeout: int):
        self.clicked = True

    async def evaluate_all(self, script: str, limit: int):
        return self.cards[:limit]


class _FakePage:
    def __init__(self, *, login: bool = False, cards: list[dict] | None = None):
        self.url = "https://www.x-mol.com/login" if login else "https://www.x-mol.com/paper/search"
        self.close_locator = _FakeLocator(visible=True)
        self.password_locator = _FakeLocator(visible=login)
        self.card_locator = _FakeLocator(cards=cards)

    def locator(self, selector: str):
        if "input[type='password']" in selector:
            return self.password_locator
        if "a[href*='/paper/']" in selector:
            return self.card_locator
        return self.close_locator


async def test_x_mol_card_extraction_normalizes_public_article_links():
    page = _FakePage(
        cards=[
            {
                "title": "Surface defect detection with transformers",
                "url": "https://www.x-mol.com/paper/detail/123",
                "text": "Surface defect detection with transformers 2025 Journal text",
                "published_date": "2025",
            }
        ]
    )

    papers = await _extract_x_mol_papers(page, limit=5)

    assert papers[0]["source"] == "x_mol"
    assert papers[0]["published_date"] == "2025"
    assert papers[0]["url"] == "https://www.x-mol.com/paper/detail/123"


async def test_optional_modal_is_closed_without_submitting_login():
    page = _FakePage()

    await _close_optional_modal(page)

    assert page.close_locator.clicked is True


async def test_login_page_is_reported_without_following_authentication():
    assert await _requires_login(_FakePage(login=True)) is True


# 2026-11 实测的 X-MOL 卡片正文：期刊 + (IF) + Pub Date + DOI + 作者 + 中文摘要
_REAL_X_MOL_CARD_TEXT = (
    "Nature Reviews Methods Primers (IF 54.2) Pub Date : 2025-01-01 , "
    "DOI:10.1038/s43586-024-00373-9 Jiye Han, Keonwoo Park, Shaun Tan "
    "光伏技术已成为应对全球能源危机和气候变化挑战的关键解决方案。"
)


def test_parse_x_mol_card_extracts_journal_impact_factor_and_authors():
    fields = parse_x_mol_card(_REAL_X_MOL_CARD_TEXT)

    assert fields["journal"] == "Nature Reviews Methods Primers"
    assert fields["impact_factor"] == 54.2
    assert fields["published_date"] == "2025-01-01"
    assert fields["doi"] == "10.1038/s43586-024-00373-9"
    assert fields["authors"] == "Jiye Han, Keonwoo Park, Shaun Tan"
    # 摘要里不应再混进期刊/日期/DOI/作者
    assert fields["abstract"].startswith("光伏技术已成为")
    assert "Pub Date" not in fields["abstract"]
    assert "10.1038/" not in fields["abstract"]


def test_parse_x_mol_card_without_impact_factor_keeps_journal():
    fields = parse_x_mol_card(
        "Acta Physica Sinica Pub Date : 2020-12-13 , DOI:10.7498/aps.64.038805 "
        "OA引人：钙钛矿太阳能电池的性能和制备方法。"
    )

    assert fields["journal"] == "Acta Physica Sinica"
    assert "impact_factor" not in fields
    assert fields["abstract"].startswith("引人：")
    assert "OA" not in fields["abstract"][:2]


def test_parse_x_mol_card_without_metadata_returns_empty_fields():
    assert parse_x_mol_card("") == {}
    assert parse_x_mol_card("   ") == {}


async def test_x_mol_extraction_fills_venue_and_impact_factor():
    page = _FakePage(
        cards=[
            {
                "title": "钙钛矿太阳能电池",
                "url": "https://doi.org/10.1038/s43586-024-00373-9",
                # 真实卡片 innerText 以标题开头（2026-11 实测），期刊名不能被标题污染
                "text": "钙钛矿太阳能电池 " + _REAL_X_MOL_CARD_TEXT,
                "published_date": "2025",
            }
        ]
    )

    papers = await _extract_x_mol_papers(page, limit=5)

    assert papers[0]["venue"] == "Nature Reviews Methods Primers"
    assert papers[0]["impact_factor"] == 54.2
    assert papers[0]["published_date"] == "2025-01-01"
    assert papers[0]["authors"] == "Jiye Han, Keonwoo Park, Shaun Tan"
    assert papers[0]["abstract"].startswith("光伏技术已成为")
