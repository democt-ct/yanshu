"""Wiki 模块测试。"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.models.wiki_page import WikiPage
from app.services.wiki_markdown import extract_wiki_links, render_markdown_html, slugify
from app.services.wiki_service import analyze_document, generate_wiki_pages


class TestWikiModel:
    """Wiki 模型测试。"""

    def test_wiki_page_has_research_direction(self):
        """WikiPage 应包含研究方向字段。"""
        page = WikiPage()
        assert hasattr(page, "research_direction")
        # 数据库默认值由迁移/列定义保证，未 flush 前实例属性为 None 是预期行为
        assert WikiPage.research_direction.default.arg == "object_detection"


class TestWikiMarkdown:
    """Wiki Markdown 处理测试。"""

    def test_extract_wiki_links(self):
        """测试双向链接提取。"""
        content = "这是 [[机器学习]] 和 [[深度学习|DL]] 的链接。"
        links = extract_wiki_links(content)
        assert "机器学习" in links
        assert "深度学习" in links
        assert "深度学习|DL" not in links

    def test_slugify(self):
        """测试 slug 生成。"""
        assert slugify("Hello World!") == "hello-world"
        assert slugify("  中文 标题  ") == "中文-标题"
        assert slugify("a--b") == "a-b"

    def test_render_markdown_html(self):
        """测试 Markdown 渲染。"""
        md = "# 标题\n\n- 项目1\n- 项目2\n\n[[链接]]"
        html = render_markdown_html(md)
        assert "<h1>标题</h1>" in html
        assert "<li>项目1</li>" in html
        assert '<a href="/wiki/pages/链接">链接</a>' in html


@pytest.mark.asyncio
class TestWikiService:
    """Wiki 服务测试。"""

    async def test_analyze_document_pseudo_mode(self):
        """测试未配置 LLM 时的伪分析模式。"""
        result = await analyze_document("这是关于机器学习和深度学习的文献内容。")
        assert "source_summary" in result
        assert "entities" in result
        assert "topics" in result
        assert isinstance(result["entities"], list)


class TestGenerateWikiPages:
    """Wiki 页面生成测试。"""

    @pytest.mark.asyncio
    async def test_generate_wiki_pages_inherit_document_direction(self):
        """生成的 WikiPage 应继承文献的研究方向。"""
        mock_document = MagicMock()
        mock_document.id = "doc-id"
        mock_document.title = "测试文献"
        mock_document.research_direction = "medical_segmentation"
        mock_document.status = "completed"
        mock_document.processing_step = ""

        mock_page = MagicMock(spec=WikiPage)
        mock_page.research_direction = "object_detection"

        async def _fake_get_or_create(*args, **kwargs):
            return mock_page

        with patch(
            "app.services.wiki_service._get_or_create_wiki_page",
            new=_fake_get_or_create,
        ):
            with patch(
                "app.services.wiki_service.analyze_document",
                new_callable=AsyncMock,
            ) as mock_analyze:
                analysis = {
                    "source_summary": "摘要",
                    "entities": [],
                    "topics": [],
                    "key_points": [],
                    "quotes": [],
                }
                mock_analyze.return_value = analysis
                pages = await generate_wiki_pages(
                    AsyncMock(), mock_document, analysis
                )

        assert len(pages) == 1
        assert pages[0].research_direction == "medical_segmentation"


class TestRetrieveWikiPages:
    """Wiki 检索方向隔离测试。"""

    @pytest.mark.asyncio
    async def test_retrieve_wiki_pages_filter_by_direction(self):
        """retrieve_wiki_pages 应按研究方向过滤。"""
        from app.services.rag_service import retrieve_wiki_pages

        mock_page = MagicMock(spec=WikiPage)
        mock_page.title = "目标检测"

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [mock_page]
        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        with patch(
            "app.services.rag_service.embed_text", new_callable=AsyncMock
        ) as mock_embed:
            mock_embed.return_value = [0.1] * 1024
            pages = await retrieve_wiki_pages(
                mock_db, "query", research_direction="object_detection"
            )

        assert len(pages) == 1
        # 验证 SQL 构造中包含了研究方向过滤
        call_args = mock_db.execute.call_args[0][0]
        compiled = str(call_args.compile(compile_kwargs={"literal_binds": True}))
        assert "research_direction" in compiled
        assert "object_detection" in compiled
