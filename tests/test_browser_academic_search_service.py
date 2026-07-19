from app.services.browser_academic_search_service import (
    _close_optional_modal,
    _extract_x_mol_papers,
    _requires_login,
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
