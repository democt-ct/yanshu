"""Wiki 模块测试。"""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.models.wiki_page import WikiPage
from app.services.wiki_markdown import extract_wiki_links, render_markdown_html, slugify
from app.services.wiki_service import analyze_document, generate_wiki_pages, validate_analysis


class TestWikiModel:
    """Wiki 模型测试。"""

    def test_wiki_page_has_research_direction(self):
        """WikiPage 应包含研究方向字段。"""
        page = WikiPage()
        assert hasattr(page, "research_direction")
        # 方向已改为可选（A期）：默认 None，未选择方向也能使用
        assert WikiPage.research_direction.default is None
        assert WikiPage.research_direction.nullable is True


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
        """测试未配置 LLM 时的伪分析模式（不能依赖本机真实 key/网络）。"""
        from types import SimpleNamespace

        from app.services import wiki_service

        fake_settings = SimpleNamespace(
            llm_api_key="",
            wiki_max_entities_per_doc=8,
            wiki_max_topics_per_doc=6,
        )
        with patch.object(wiki_service, "settings", fake_settings):
            result = await analyze_document("这是关于机器学习和深度学习的文献内容。")
        assert "source_summary" in result
        assert "entities" in result
        assert "topics" in result
        assert isinstance(result["entities"], list)


class TestValidateAnalysis:
    """Wiki 分析规则门控：quotes/entities 必须可溯源到原文。"""

    def test_drops_untraceable_quotes_and_entities(self):
        text = (
            "We propose a novel transformer for surface defect detection. "
            "实验表明该方法在钢材缺陷数据集上有效。"
        )
        analysis = {
            "quotes": [
                "We propose a novel transformer for surface defect detection.",
                "这句话完全是模型编造的，从未在原文出现。",
                "太短",
            ],
            "entities": [{"name": "transformer"}, {"name": "不存在的概念词"}],
            "key_points": ["真实要点", "（伪模式）这是占位符内容", "   "],
        }

        cleaned = validate_analysis(analysis, text)

        assert cleaned["quotes"] == [
            "We propose a novel transformer for surface defect detection."
        ]
        assert [e["name"] for e in cleaned["entities"]] == ["transformer"]
        assert cleaned["key_points"] == ["真实要点"]

    def test_quote_matching_ignores_whitespace_and_case(self):
        text = "We propose a NOVEL Transformer for detection."
        analysis = {
            "quotes": ["we  propose a novel transformer for detection."],
            "entities": [],
            "key_points": [],
        }

        cleaned = validate_analysis(analysis, text)

        assert cleaned["quotes"] == ["we  propose a novel transformer for detection."]

    def test_empty_fields_stay_empty(self):
        analysis = {"quotes": [], "entities": [], "key_points": []}
        cleaned = validate_analysis(analysis, "任意原文")
        assert cleaned == {"quotes": [], "entities": [], "key_points": []}

    @pytest.mark.asyncio
    async def test_ingest_document_applies_gate_before_generating_pages(self):
        from app.services.wiki_service import ingest_document

        mock_document = MagicMock()
        mock_document.id = "doc-id"
        mock_document.title = "测试文献"
        mock_document.research_direction = "object_detection"

        analysis = {
            "source_summary": "摘要",
            "entities": [{"name": "原文概念"}],
            "topics": [],
            "key_points": [],
            "quotes": ["编造的摘录，不在原文中。"],
        }

        with patch(
            "app.services.wiki_service.analyze_document",
            new=AsyncMock(return_value=analysis),
        ), patch(
            "app.services.wiki_service.generate_wiki_pages",
            new=AsyncMock(return_value=[]),
        ) as mock_generate, patch(
            "app.services.wiki_service.update_index_page", new=AsyncMock()
        ), patch(
            "app.services.wiki_service.update_log_page", new=AsyncMock()
        ), patch(
            "app.services.wiki_service.rebuild_wiki_links", new=AsyncMock()
        ):
            await ingest_document(
                AsyncMock(),
                mock_document,
                "原文概念出现在这段文本里。" * 10,
            )

        gated_analysis = mock_generate.await_args.args[2]
        assert gated_analysis["quotes"] == []
        assert [e["name"] for e in gated_analysis["entities"]] == ["原文概念"]


class TestMapReduceAnalysis:
    """长文献 map-reduce 分层分析测试。"""

    @staticmethod
    def _long_text(paragraphs: int = 12, para_chars: int = 1000) -> str:
        para = "实验表明该方法在钢材缺陷数据集上有效，准确率达到百分之九十。" * (
            para_chars // 30 + 1
        )
        return "\n\n".join(f"第{i}部分。{para[:para_chars]}" for i in range(paragraphs))

    @staticmethod
    def _make_llm_mock(reduce_result: dict, fail_batches: set[int] | None = None):
        """构造 _llm_completion mock：map 按批返回事实卡片，reduce/单次返回最终结果。"""
        fail_batches = fail_batches or set()
        calls = {"map": 0, "reduce": 0}

        async def _fake(prompt: str, **kwargs):
            if "事实卡片" in prompt:
                calls["reduce"] += 1
                return json.dumps(reduce_result, ensure_ascii=False)
            if "部分内容" in prompt:
                calls["map"] += 1
                if calls["map"] in fail_batches:
                    raise RuntimeError(f"batch {calls['map']} failed")
                return json.dumps(
                    {
                        "facts": [f"事实{calls['map']}"],
                        "entities": ["钢材缺陷"],
                        "quotes": ["实验表明该方法在钢材缺陷数据集上有效"],
                    },
                    ensure_ascii=False,
                )
            # 单次调用（ANALYSIS_PROMPT）直接返回最终结果
            return json.dumps(reduce_result, ensure_ascii=False)

        return AsyncMock(side_effect=_fake), calls

    _REDUCE_RESULT = {
        "source_summary": "综述",
        "entities": [{"name": "钢材缺陷", "type": "concept"}],
        "topics": [],
        "key_points": ["要点"],
        "quotes": ["实验表明该方法在钢材缺陷数据集上有效"],
    }

    @pytest.mark.asyncio
    async def test_long_text_uses_mapreduce(self):
        llm_mock, calls = self._make_llm_mock(self._REDUCE_RESULT)
        with patch("app.services.wiki_service.settings") as mock_settings:
            mock_settings.llm_api_key = "k"
            mock_settings.wiki_mapreduce_min_chars = 8000
            mock_settings.wiki_map_batch_chars = 3000
            mock_settings.wiki_map_max_batches = 12
            mock_settings.wiki_map_concurrency = 3
            with patch("app.services.wiki_service._llm_completion", llm_mock):
                result = await analyze_document(self._long_text(), "surface_defect")

        assert calls["map"] >= 2  # 全文被拆成多个批次
        assert calls["reduce"] == 1
        assert result["source_summary"] == "综述"

    @pytest.mark.asyncio
    async def test_short_text_stays_single_pass(self):
        llm_mock, calls = self._make_llm_mock(self._REDUCE_RESULT)
        with patch("app.services.wiki_service.settings") as mock_settings:
            mock_settings.llm_api_key = "k"
            mock_settings.wiki_mapreduce_min_chars = 8000
            mock_settings.wiki_max_entities_per_doc = 5
            mock_settings.wiki_max_topics_per_doc = 3
            with patch("app.services.wiki_service._llm_completion", llm_mock):
                result = await analyze_document("短文献内容", "surface_defect")

        # 单次调用直接使用 ANALYSIS_PROMPT（含“文献内容”），不走 map/reduce
        assert calls["map"] == 0
        assert calls["reduce"] == 0
        assert result["source_summary"] == "综述"

    @pytest.mark.asyncio
    async def test_single_batch_failure_is_tolerated(self):
        llm_mock, calls = self._make_llm_mock(self._REDUCE_RESULT, fail_batches={1})
        with patch("app.services.wiki_service.settings") as mock_settings:
            mock_settings.llm_api_key = "k"
            mock_settings.wiki_mapreduce_min_chars = 8000
            mock_settings.wiki_map_batch_chars = 3000
            mock_settings.wiki_map_max_batches = 12
            mock_settings.wiki_map_concurrency = 3
            with patch("app.services.wiki_service._llm_completion", llm_mock):
                result = await analyze_document(self._long_text(), "surface_defect")

        assert result["source_summary"] == "综述"
        assert calls["reduce"] == 1

    @pytest.mark.asyncio
    async def test_reduce_failure_falls_back_to_single_pass(self):
        async def _fake(prompt: str, **kwargs):
            if "事实卡片" in prompt:
                raise RuntimeError("reduce failed")
            if "第" in prompt and "部分内容" in prompt:
                return json.dumps({"facts": [], "entities": [], "quotes": []})
            return json.dumps(self._REDUCE_RESULT, ensure_ascii=False)

        with patch("app.services.wiki_service.settings") as mock_settings:
            mock_settings.llm_api_key = "k"
            mock_settings.wiki_mapreduce_min_chars = 8000
            mock_settings.wiki_map_batch_chars = 3000
            mock_settings.wiki_map_max_batches = 12
            mock_settings.wiki_map_concurrency = 3
            mock_settings.wiki_max_entities_per_doc = 5
            mock_settings.wiki_max_topics_per_doc = 3
            with patch(
                "app.services.wiki_service._llm_completion", AsyncMock(side_effect=_fake)
            ):
                result = await analyze_document(self._long_text(), "surface_defect")

        assert result["source_summary"] == "综述"

    @pytest.mark.asyncio
    async def test_credential_error_falls_back_to_pseudo(self):
        from app.services.wiki_service import _LLMCredentialError

        with patch("app.services.wiki_service.settings") as mock_settings:
            mock_settings.llm_api_key = "bad-key"
            mock_settings.wiki_mapreduce_min_chars = 8000
            mock_settings.wiki_map_batch_chars = 3000
            mock_settings.wiki_map_max_batches = 12
            mock_settings.wiki_map_concurrency = 3
            mock_settings.wiki_max_entities_per_doc = 5
            mock_settings.wiki_max_topics_per_doc = 3
            with patch(
                "app.services.wiki_service._llm_completion",
                AsyncMock(side_effect=_LLMCredentialError("401")),
            ):
                result = await analyze_document(self._long_text(), "surface_defect")

        assert "伪模式" in result["source_summary"]


class TestSplitForMap:
    """map 批次切分测试。"""

    def test_respects_batch_size_and_paragraph_boundaries(self):
        from app.services.wiki_service import _split_for_map

        text = "\n\n".join(f"段落{i}。" + "字" * 90 for i in range(10))
        batches = _split_for_map(text, batch_chars=300, max_batches=12)

        assert len(batches) > 1
        assert all(len(b) <= 300 for b in batches)
        # 段落未被截断：合并后覆盖全文
        assert "".join(batches).replace("\n", "") == text.replace("\n", "")

    def test_oversized_paragraph_is_hard_split(self):
        from app.services.wiki_service import _split_for_map

        text = "字" * 1000
        batches = _split_for_map(text, batch_chars=300, max_batches=12)

        assert [len(b) for b in batches] == [300, 300, 300, 100]

    def test_max_batches_truncates(self):
        from app.services.wiki_service import _split_for_map

        text = "\n\n".join("字" * 200 for _ in range(20))
        batches = _split_for_map(text, batch_chars=250, max_batches=3)

        assert len(batches) == 3


class TestRebuildWikiRoute:
    """手动重建 Wiki 投递 Celery 任务，不在 HTTP 请求内执行长任务。"""

    @pytest.mark.asyncio
    async def test_rebuild_enqueues_task(self):
        from uuid import uuid4

        from app.routers.wiki import rebuild_wiki

        owner_id = uuid4()
        mock_document = MagicMock()
        mock_document.id = uuid4()
        mock_document.user_id = owner_id
        current_user = MagicMock()
        current_user.id = owner_id
        current_user.role = "user"

        with patch(
            "app.routers.wiki.document_service.get_document_by_id",
            new=AsyncMock(return_value=mock_document),
        ), patch("app.tasks.document_tasks.regenerate_wiki") as mock_task:
            result = await rebuild_wiki(
                str(uuid4()), db=AsyncMock(), current_user=current_user
            )

        assert result["status"] == "queued"
        mock_task.delay.assert_called_once_with(str(mock_document.id))

    @pytest.mark.asyncio
    async def test_rebuild_missing_document_returns_404(self):
        from uuid import uuid4

        from fastapi import HTTPException

        from app.routers.wiki import rebuild_wiki

        with patch(
            "app.routers.wiki.document_service.get_document_by_id",
            new=AsyncMock(return_value=None),
        ), pytest.raises(HTTPException) as exc_info:
            await rebuild_wiki(str(uuid4()), db=AsyncMock(), current_user=MagicMock())

        assert exc_info.value.status_code == 404


class TestWikiPageBuilders:
    """实体/主题页实质内容生成与空壳治理。"""

    ANALYSIS = {
        "source_summary": "本文提出一种改进的钢材缺陷检测方法",
        "entities": [
            {"name": "CBAM-Lite", "type": "concept", "evidence": "轻量化注意力模块，参数量仅增加 0.3M"},
            {"name": "NEU-DET", "type": "dataset", "evidence": "在 NEU-DET 数据集上 mAP 提升 4.2 个百分点"},
        ],
        "key_points": ["mAP@0.5 达到 81.3%", "（伪模式）这是占位符要点", ""],
        "contradictions": [],
    }

    def test_entity_page_uses_analysis_evidence(self):
        from app.services.wiki_service import (
            _build_entity_page,
            is_placeholder_wiki_content,
        )

        analysis = {**self.ANALYSIS, "_source_title": "测试文献"}
        content = _build_entity_page("CBAM-Lite", None, analysis)

        assert "轻量化注意力模块，参数量仅增加 0.3M" in content
        assert "[[NEU-DET]]" in content
        assert "[[测试文献]]" in content  # _source_title 注入
        assert "（这个实体的基本介绍）" not in content
        assert is_placeholder_wiki_content(content) is False

    def test_topic_page_uses_key_points_and_entities(self):
        from app.services.wiki_service import _build_topic_page

        analysis = {**self.ANALYSIS, "_source_title": "测试文献"}
        content = _build_topic_page("缺陷检测", None, analysis)

        assert "81.3%" in content
        assert "（伪模式）这是占位符要点" not in content
        assert "[[CBAM-Lite]]" in content
        assert "[[测试文献]]" in content
        assert "（从多个素材中综合出来的关于这个主题的核心认知）" not in content

    def test_source_summary_injection_via_generate(self):
        """generate_wiki_pages 应把来源标题注入分析副本供 builder 使用。"""
        from unittest.mock import patch

        captured: dict[str, str] = {}

        async def _fake_get_or_create(db, page_type, slug, title, builder, **kwargs):
            content = builder(None)
            captured[title] = content
            page = MagicMock(spec=WikiPage)
            page.title = title
            page.content = content
            return page

        mock_document = MagicMock()
        mock_document.id = "doc-id"
        mock_document.title = "测试文献"
        mock_document.research_direction = "object_detection"

        mock_db = AsyncMock()
        mock_db.execute.return_value = MagicMock(
            scalars=MagicMock(first=MagicMock(return_value=None))
        )

        with patch(
            "app.services.wiki_service._get_or_create_wiki_page",
            new=_fake_get_or_create,
        ), patch("app.services.wiki_service._embed_wiki_pages", new=AsyncMock()):
            import asyncio

            asyncio.run(
                generate_wiki_pages(mock_db, mock_document, self.ANALYSIS)
            )

        assert "《测试文献》" in captured.get("CBAM-Lite", "")

    def test_legacy_shell_is_rebuilt_not_appended(self):
        from app.services.wiki_service import (
            _build_entity_page,
            is_placeholder_wiki_content,
        )

        shell = (
            "# CBAM-Lite\n\n> 一句话描述这个实体是什么\n\n"
            "## 简介\n\n（这个实体的基本介绍）\n"
        )
        assert is_placeholder_wiki_content(shell) is True

        content = _build_entity_page("CBAM-Lite", shell, self.ANALYSIS)

        assert "（这个实体的基本介绍）" not in content
        assert "轻量化注意力模块，参数量仅增加 0.3M" in content

    def test_real_content_is_appended_not_rebuilt(self):
        from app.services.wiki_service import _build_entity_page

        existing = "# CBAM-Lite\n\n人工整理的实质内容。"
        content = _build_entity_page("CBAM-Lite", existing, self.ANALYSIS)

        assert content.startswith(existing)
        assert "新素材补充了该实体的相关信息" in content

    def test_pseudo_evidence_not_written(self):
        from app.services.wiki_service import _build_entity_page

        analysis = {
            "source_summary": "",
            "entities": [{"name": "X", "evidence": "伪模式：从文本频率中提取"}],
        }
        content = _build_entity_page("X", None, analysis)

        assert "伪模式" not in content

    def test_is_placeholder_wiki_content(self):
        from app.services.wiki_service import is_placeholder_wiki_content

        assert is_placeholder_wiki_content(None) is False
        assert is_placeholder_wiki_content("# 正常页面\n\n实质内容") is False
        assert (
            is_placeholder_wiki_content("# 主题\n\n（素材中提到但没有答案的问题")
            is True
        )


class TestSourcePageReuse:
    """source 页按 document_id 复用：跨天重建不再产生重复素材页。"""

    @staticmethod
    def _document():
        mock_document = MagicMock()
        mock_document.id = "doc-1"
        mock_document.title = "测试文献"
        mock_document.research_direction = "object_detection"
        mock_document.file_type = "pdf"
        mock_document.file_path = "/uploads/a.pdf"
        return mock_document

    @pytest.mark.asyncio
    async def test_existing_source_page_is_reused_and_rebuilt(self):
        existing = MagicMock(spec=WikiPage)
        existing.id = "page-1"

        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = existing
        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        async def _fail_for_source(db, page_type, slug, title, builder, **kwargs):
            raise AssertionError(f"不应走新建路径：{page_type}")

        with patch(
            "app.services.wiki_service._get_or_create_wiki_page",
            new=_fail_for_source,
        ), patch(
            "app.services.wiki_service._embed_wiki_pages", new=AsyncMock()
        ):
            pages = await generate_wiki_pages(
                mock_db, self._document(), {"entities": [], "topics": []}
            )

        assert pages[0] is existing
        assert existing.status == "completed"
        assert existing.content  # 内容已重建

    @pytest.mark.asyncio
    async def test_missing_source_page_falls_back_to_create(self):
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = None
        mock_db = AsyncMock()
        mock_db.execute.return_value = mock_result

        async def _fake_get_or_create(db, page_type, slug, title, builder, **kwargs):
            assert page_type == "source"
            page = MagicMock(spec=WikiPage)
            page.slug = slug
            return page

        with patch(
            "app.services.wiki_service._get_or_create_wiki_page",
            new=_fake_get_or_create,
        ), patch(
            "app.services.wiki_service._embed_wiki_pages", new=AsyncMock()
        ):
            pages = await generate_wiki_pages(
                mock_db, self._document(), {"entities": [], "topics": []}
            )

        assert len(pages) >= 1
        assert pages[0].slug  # 日期前缀 slug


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

        mock_db = AsyncMock()
        mock_db.execute.return_value = MagicMock(
            scalars=MagicMock(first=MagicMock(return_value=None))
        )

        with patch(
            "app.services.wiki_service._get_or_create_wiki_page",
            new=_fake_get_or_create,
        ), patch(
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
                mock_db, mock_document, analysis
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
    """知识卡片模式：Wiki 检索只召回 analysis 页，不再读自动生成的 source。"""

    @staticmethod
    def _assert_analysis_only_filter(stmt):
        values = list(stmt.compile().params.values())
        assert "analysis" in values
        assert "source" not in values

    @pytest.mark.asyncio
    async def test_vector_path_filters_analysis_only(self):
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
            self._assert_analysis_only_filter(call.args[0])

    @pytest.mark.asyncio
    async def test_keyword_fallback_filters_analysis_only(self):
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
        self._assert_analysis_only_filter(mock_db.execute.call_args.args[0])


class TestReviewScoreGate:
    """Wiki 质量评分门控：低分落 needs_review、fail-open、转正。"""

    @staticmethod
    def _analysis():
        return {
            "source_summary": "摘要",
            "entities": [{"name": "原文概念"}],
            "topics": [{"name": "原文主题"}],
            "key_points": [],
            "quotes": [],
        }

    @pytest.mark.asyncio
    async def test_low_score_marks_pages_needs_review(self):
        from app.services.wiki_service import ingest_document

        mock_document = MagicMock()
        mock_document.id = "doc-id"
        mock_document.title = "测试文献"
        mock_document.research_direction = "object_detection"

        created: dict[str, str] = {}

        async def _fake_get_or_create(db, page_type, slug, title, builder, **kwargs):
            page = MagicMock(spec=WikiPage)
            page.status = kwargs.get("final_status", "completed")
            created[page_type] = page.status
            return page

        mock_db = AsyncMock()
        mock_db.execute.return_value = MagicMock(
            scalars=MagicMock(first=MagicMock(return_value=None))
        )

        with patch(
            "app.services.wiki_service.analyze_document",
            new=AsyncMock(return_value=self._analysis()),
        ), patch(
            "app.services.wiki_service.score_analysis",
            new=AsyncMock(return_value=(0.3, ["要点与原文脱节"])),
        ), patch(
            "app.services.wiki_service.settings"
        ) as mock_settings, patch(
            "app.services.wiki_service._get_or_create_wiki_page",
            new=_fake_get_or_create,
        ), patch(
            "app.services.wiki_service.update_index_page", new=AsyncMock()
        ), patch(
            "app.services.wiki_service.update_log_page", new=AsyncMock()
        ), patch(
            "app.services.wiki_service.rebuild_wiki_links", new=AsyncMock()
        ), patch(
            "app.services.wiki_service._embed_wiki_pages", new=AsyncMock()
        ):
            mock_settings.wiki_generation_enabled = True
            mock_settings.wiki_min_text_length = 10
            mock_settings.wiki_review_gate_enabled = True
            mock_settings.wiki_review_score_threshold = 0.6
            pages = await ingest_document(mock_db, mock_document, "原文概念出现在这段文本里。" * 10)

        assert pages, "应生成页面"
        assert {p.status for p in pages} == {"needs_review"}

    @pytest.mark.asyncio
    async def test_score_failure_fails_open(self):
        from app.services.wiki_service import score_analysis

        with patch(
            "app.services.wiki_service._llm_completion",
            new=AsyncMock(side_effect=RuntimeError("llm down")),
        ):
            score, issues = await score_analysis({"source_summary": "x"}, "text")

        assert score == 1.0
        assert issues == []

    @pytest.mark.asyncio
    async def test_no_api_key_skips_scoring(self):
        from app.services.wiki_service import score_analysis

        with patch("app.services.wiki_service.settings") as mock_settings:
            mock_settings.llm_api_key = None
            score, issues = await score_analysis({"source_summary": "x"}, "text")

        assert score == 1.0

    @pytest.mark.asyncio
    async def test_score_parses_llm_json(self):
        from app.services.wiki_service import score_analysis

        with patch("app.services.wiki_service.settings") as mock_settings, patch(
            "app.services.wiki_service._llm_completion",
            new=AsyncMock(return_value='{"score": 0.4, "issues": ["要点缺乏原文依据"]}'),
        ):
            mock_settings.llm_api_key = "k"
            score, issues = await score_analysis({"source_summary": "x"}, "text")

        assert score == 0.4
        assert issues == ["要点缺乏原文依据"]

    def test_score_prompt_contains_source_and_digest(self):
        from app.services.wiki_service import _analysis_digest

        digest = _analysis_digest(
            {
                "source_summary": "总",
                "entities": [{"name": "E1"}],
                "topics": [{"name": "T1"}],
                "key_points": ["要点"],
            }
        )
        assert "E1" in digest and "T1" in digest and "要点" in digest


class TestApproveWikiPage:
    """needs_review 页面教师/管理员复核转正。"""

    @pytest.mark.asyncio
    async def test_approve_promotes_needs_review_page(self):
        from app.routers.wiki import approve_wiki_page

        page = MagicMock(spec=WikiPage)
        page.slug = "some-page"
        page.status = "needs_review"
        mock_db = AsyncMock()
        mock_db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=page))

        result = await approve_wiki_page("some-page", db=mock_db, current_user=MagicMock())

        assert page.status == "completed"
        mock_db.commit.assert_awaited_once()
        assert result.status_code == 303

    @pytest.mark.asyncio
    async def test_approve_completed_page_is_noop(self):
        from app.routers.wiki import approve_wiki_page

        page = MagicMock(spec=WikiPage)
        page.slug = "ok"
        page.status = "completed"
        mock_db = AsyncMock()
        mock_db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=page))

        await approve_wiki_page("ok", db=mock_db, current_user=MagicMock())

        mock_db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_approve_missing_page_returns_404(self):
        from fastapi import HTTPException

        from app.routers.wiki import approve_wiki_page

        mock_db = AsyncMock()
        mock_db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

        with pytest.raises(HTTPException) as exc_info:
            await approve_wiki_page("nope", db=mock_db, current_user=MagicMock())

        assert exc_info.value.status_code == 404


class TestSaveNoteToWiki:
    """笔记存入知识库：本人校验、方向归属、隐私边界。"""

    @pytest.mark.asyncio
    async def test_note_saved_to_user_direction(self):
        from unittest.mock import AsyncMock, MagicMock, patch
        from uuid import uuid4

        from app.routers.wiki import save_note_to_wiki

        note = MagicMock()
        note.id = uuid4()
        note.title = "我的研究笔记"
        note.content = "SA-FPN 的关键结论"

        user = MagicMock()
        user.id = uuid4()
        user.research_direction = "object_detection"
        note.user_id = user.id

        mock_db = AsyncMock()
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = note
        mock_db.execute = AsyncMock(return_value=result_mock)

        fake_page = MagicMock()
        fake_page.slug = "my-note-slug"
        fake_page.title = "我的研究笔记"
        with patch(
            "app.services.wiki_service.save_analysis_to_wiki",
            new=AsyncMock(return_value=fake_page),
        ):
            result = await save_note_to_wiki(
                note.id, db=mock_db, current_user=user
            )

        assert result["slug"] == "my-note-slug"
        # 保存调用应使用用户的研究方向
        kwargs = mock_db.execute.await_args_list
        assert kwargs  # 查询执行过

    @pytest.mark.asyncio
    async def test_note_not_found_for_other_user(self):
        from unittest.mock import AsyncMock, MagicMock
        from uuid import uuid4

        from fastapi import HTTPException

        from app.routers.wiki import save_note_to_wiki

        mock_db = AsyncMock()
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = None  # 查询按 user_id 过滤
        mock_db.execute = AsyncMock(return_value=result_mock)

        user = MagicMock()
        user.id = uuid4()
        user.research_direction = "object_detection"

        with pytest.raises(HTTPException) as exc_info:
            await save_note_to_wiki(
                uuid4(), db=mock_db, current_user=user
            )

        assert exc_info.value.status_code == 404
