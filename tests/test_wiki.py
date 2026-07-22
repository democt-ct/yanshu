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
        mock_page.title = "测试页面"
        mock_page.content = "测试内容"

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

class TestStripWikiFrontmatter:
    """strip_wiki_frontmatter 剥离噪声节测试。"""

    def test_strips_frontmatter_and_metadata_section(self):
        from app.services.wiki_markdown import strip_wiki_frontmatter

        content = (
            "---\ntags: [素材摘要]\ncreated: 2026-07-20\nsource_path: /uploads/a.pdf\n---\n\n"
            "# YOLO 素材摘要\n\n> 一句话总结\n\n"
            "## 基本信息\n\n- **来源类型**：PDF\n- **原文位置**：/uploads/a.pdf\n\n"
            "## 核心观点\n\n1. **要点1**：单阶段检测"
        )
        result = strip_wiki_frontmatter(content)
        assert "source_path" not in result
        assert "原文位置" not in result
        assert "---" not in result
        assert "单阶段检测" in result
        assert "一句话总结" in result

    def test_keeps_non_metadata_basic_info_section(self):
        """基本信息节若非元数据罗列则保留。"""
        from app.services.wiki_markdown import strip_wiki_frontmatter

        content = "# 页面\n\n## 基本信息\n\n这是正文知识描述。\n\n## 其他\n\n内容"
        result = strip_wiki_frontmatter(content)
        assert "这是正文知识描述。" in result

    def test_no_frontmatter_unchanged(self):
        from app.services.wiki_markdown import strip_wiki_frontmatter

        assert strip_wiki_frontmatter("# 标题\n\n正文") == "# 标题\n\n正文"


class TestEmbedWikiPages:
    """Wiki 向量化前剥离 frontmatter 测试。"""

    @pytest.mark.asyncio
    async def test_embed_wiki_pages_strips_frontmatter(self):
        from app.services.wiki_service import _embed_wiki_pages

        page = MagicMock(spec=WikiPage)
        page.title = "YOLO 素材摘要"
        page.content = (
            "---\ntags: [素材摘要]\nsource_path: /uploads/a.pdf\n---\n\n"
            "# YOLO 素材摘要\n\n"
            "## 基本信息\n\n- **来源类型**：PDF\n- **原文位置**：/uploads/a.pdf\n\n"
            "## 核心观点\n\n1. **要点1**：单阶段检测"
        )
        with patch(
            "app.services.wiki_service.embed_texts", new_callable=AsyncMock
        ) as mock_embed:
            mock_embed.return_value = [[0.1] * 1024]
            await _embed_wiki_pages([page])

        embedded_text = mock_embed.await_args.args[0][0]
        assert "source_path" not in embedded_text
        assert "原文位置" not in embedded_text
        assert "---" not in embedded_text
        assert "单阶段检测" in embedded_text
        assert page.embedding == [0.1] * 1024


class TestRetrieveWikiPagesTypeFilter:
    """Wiki 检索只召回 source/analysis 页（排除空壳 entity/topic）。"""

    @staticmethod
    def _assert_source_analysis_filter(stmt):
        params = stmt.compile().params
        assert ["source", "analysis"] in list(params.values())

    @pytest.mark.asyncio
    async def test_vector_path_filters_source_and_analysis(self):
        from app.services.rag_service import retrieve_wiki_pages

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        with patch(
            "app.services.rag_service.embed_text", new_callable=AsyncMock
        ) as mock_embed:
            mock_embed.return_value = [0.1] * 1024
            await retrieve_wiki_pages(mock_db, "query")

        # 向量路径未命中后可能回退关键词路径，所有执行的 SQL 都应使用同一过滤
        assert mock_db.execute.call_count >= 1
        for call in mock_db.execute.call_args_list:
            self._assert_source_analysis_filter(call.args[0])

    @pytest.mark.asyncio
    async def test_keyword_fallback_filters_source_and_analysis(self):
        from app.services.rag_service import retrieve_wiki_pages

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        with patch(
            "app.services.rag_service.embed_text",
            new_callable=AsyncMock,
            side_effect=RuntimeError("embedding down"),
        ):
            await retrieve_wiki_pages(mock_db, "目标检测")

        assert mock_db.execute.call_count == 1
        self._assert_source_analysis_filter(mock_db.execute.call_args.args[0])
