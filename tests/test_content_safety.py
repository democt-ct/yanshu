"""内容安全服务单元测试：AC 敏感词匹配 + 图片安全判定 + 分发。"""

from pathlib import Path
from unittest.mock import patch

from app.services import content_safety_service as css
from app.services.document_parser import ParsedDocument


class TestAhoCorasick:
    def test_matches_single_word(self):
        ac = css.AhoCorasick(["赌博", "毒品"])
        assert ac.search("网络赌博是违法行为") == ["赌博"]

    def test_matches_multiple_words_in_order(self):
        ac = css.AhoCorasick(["诈骗", "赌博"])
        hits = ac.search("先赌博后诈骗，都违法")
        assert hits == ["赌博", "诈骗"]

    def test_matches_overlapping_fail_link(self):
        # 验证 fail 链接：ab 与 b 的命中
        ac = css.AhoCorasick(["ab", "bc"])
        assert ac.search("abc") == ["ab", "bc"]

    def test_no_match_returns_empty(self):
        ac = css.AhoCorasick(["赌博"])
        assert ac.search("这是一段正常的科研文本") == []

    def test_empty_words_ok(self):
        ac = css.AhoCorasick([])
        assert ac.search("任意文本") == []


class TestAssess:
    def _enable(self, tmp_path: Path, words: list[str]):
        word_file = tmp_path / "words.txt"
        word_file.write_text("\n".join(words), encoding="utf-8")
        from app.config import get_settings

        settings = get_settings()
        return (
            patch.object(settings, "content_safety_enabled", True),
            patch.object(settings, "content_safety_words_path", str(word_file)),
        )

    def test_image_safe(self):
        parsed = ParsedDocument(text="描述", metadata={"safe": True, "category": "chart"})
        v = css.assess_image(parsed)
        assert v.verdict == css.VERDICT_SAFE
        assert v.category == "chart"

    def test_image_unsafe(self):
        parsed = ParsedDocument(
            text="描述", metadata={"safe": False, "unsafe_reason": "涉黄", "category": "photo"}
        )
        v = css.assess_image(parsed)
        assert v.verdict == css.VERDICT_UNSAFE_IMAGE
        assert "涉黄" in v.reason

    def test_text_hit_sensitive_word(self, tmp_path: Path):
        enable, words = self._enable(tmp_path, ["赌博"])
        with enable, words:
            v = css.assess_text("文中提到赌博问题")
        assert v.verdict == css.VERDICT_SENSITIVE_TEXT
        assert v.matched_words == ["赌博"]

    def test_text_clean(self, tmp_path: Path):
        enable, words = self._enable(tmp_path, ["赌博"])
        with enable, words:
            v = css.assess_text("这是正常的学术内容")
        assert v.verdict == css.VERDICT_SAFE

    def test_assess_content_dispatches_by_type(self, tmp_path: Path):
        enable, words = self._enable(tmp_path, ["赌博"])
        with enable, words:
            img = css.assess_content("png", ParsedDocument(text="x", metadata={"safe": True}))
            assert img.verdict == css.VERDICT_SAFE
            txt = css.assess_content("pdf", ParsedDocument(text="赌博", metadata={}))
            assert txt.verdict == css.VERDICT_SENSITIVE_TEXT

    def test_disabled_returns_safe(self, tmp_path: Path):
        from app.config import get_settings

        settings = get_settings()
        with (
            patch.object(settings, "content_safety_enabled", False),
            patch.object(
                settings, "content_safety_words_path", str(tmp_path / "nonexistent.txt")
            ),
        ):
            v = css.assess_content("pdf", ParsedDocument(text="赌博", metadata={}))
        assert v.verdict == css.VERDICT_SAFE
