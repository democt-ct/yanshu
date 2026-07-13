"""搜索相关 Pydantic schema。"""

from pydantic import BaseModel, ConfigDict, Field


class SearchResultItem(BaseModel):
    """搜索结果单项。"""

    source: str = Field(..., description="arxiv / semantic_scholar / openalex")
    paper_id: str
    title: str
    authors: str = ""
    abstract: str = ""
    url: str = ""
    published_date: str = ""
    venue: str = ""  # 期刊/会议名称
    cited_by_count: int = 0  # 被引用次数
    journal_tier: str = ""  # 期刊等级标签，如 "CCF-A", "SCI-1区"


class TopSearchResponse(BaseModel):
    """顶刊顶会搜索响应。"""

    papers: list[SearchResultItem]
    total: int
    filtered_count: int  # 白名单过滤后的数量
    direction: str = ""  # 搜索方向


class BookmarkCreate(BaseModel):
    """创建收藏请求。"""

    paper_id: str
    source: str
    title: str
    authors: str = ""
    abstract: str = ""
    url: str = ""
    published_date: str = ""


class BookmarkResponse(BaseModel):
    """收藏响应。"""

    id: str
    user_id: str
    paper_id: str
    source: str
    title: str
    authors: str = ""
    abstract: str = ""
    url: str = ""
    published_date: str = ""
    is_read: bool = False

    model_config = ConfigDict(from_attributes=True)
