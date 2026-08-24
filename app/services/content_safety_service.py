"""内容安全检测：图片合规判定（VLM 结构化输出） + 文本敏感词匹配（AC 自动机）。

设计：图片的安全结论由视觉模型在解析阶段一次性产出（见 document_parser._parse_image
的 safe/category/unsafe_reason 字段），本模块只做「读取判定」；文本侧使用自研
Aho-Corasick 自动机 + 可配置词表做敏感词匹配。两者都是 fail-closed：判定不可用时
按需由调用方决定拦截策略。
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from app.config import get_settings
from app.services.document_parser import ParsedDocument
from app.services.upload_service import IMAGE_TYPES

logger = logging.getLogger(__name__)
settings = get_settings()

VERDICT_SAFE = "safe"
VERDICT_UNSAFE_IMAGE = "unsafe_image"
VERDICT_SENSITIVE_TEXT = "sensitive_text"


@dataclass
class SafetyVerdict:
    """内容安全判定结果。"""

    verdict: str  # safe / unsafe_image / sensitive_text
    reason: str
    category: str | None = None
    matched_words: list[str] | None = None


class AhoCorasick:
    """纯 Python 的 Aho-Corasick 多模式匹配（无第三方依赖）。"""

    __slots__ = ("_goto", "_fail", "_output")

    def __init__(self, words: list[str]) -> None:
        self._goto: list[dict[str, int]] = [{}]
        self._fail: list[int] = [0]
        self._output: list[list[str]] = [[]]
        for word in words:
            word = word.strip()
            if not word:
                continue
            self._insert(word)
        self._build()

    def _insert(self, word: str) -> None:
        state = 0
        for ch in word:
            nxt = self._goto[state].get(ch)
            if nxt is None:
                nxt = len(self._goto)
                self._goto[state][ch] = nxt
                self._goto.append({})
                self._fail.append(0)
                self._output.append([])
            state = nxt
        self._output[state].append(word)

    def _build(self) -> None:
        queue: deque[int] = deque()
        for _, nxt in self._goto[0].items():
            self._fail[nxt] = 0
            queue.append(nxt)
        while queue:
            state = queue.popleft()
            for ch, nxt in self._goto[state].items():
                queue.append(nxt)
                fail = self._fail[state]
                while fail and ch not in self._goto[fail]:
                    fail = self._fail[fail]
                self._fail[nxt] = self._goto[fail].get(ch, 0)
                self._output[nxt].extend(self._output[self._fail[nxt]])

    def search(self, text: str) -> list[str]:
        """返回在 text 中命中的敏感词（去重，按首次出现顺序）。"""
        state = 0
        matched: list[str] = []
        seen: set[str] = set()
        for ch in text:
            while state and ch not in self._goto[state]:
                state = self._fail[state]
            state = self._goto[state].get(ch, 0)
            for word in self._output[state]:
                if word not in seen:
                    seen.add(word)
                    matched.append(word)
        return matched


_automaton: AhoCorasick | None = None
_words_path_key: str | None = None


def _load_words(path: Path) -> list[str]:
    words: list[str] = []
    if not path.exists():
        logger.warning("敏感词表不存在: %s", path)
        return words
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            words.append(line)
    return words


def _get_automaton() -> AhoCorasick | None:
    """懒加载敏感词自动机；词表路径或内容变化时重建。"""
    global _automaton, _words_path_key
    path = Path(settings.content_safety_words_path)
    key = str(path.resolve())
    if _automaton is not None and _words_path_key == key:
        return _automaton
    words = _load_words(path)
    _words_path_key = key
    _automaton = AhoCorasick(words)
    return _automaton


def scan_text(text: str) -> list[str]:
    """扫描文本中的敏感词，返回命中的词列表。"""
    if not text or not settings.content_safety_enabled:
        return []
    automaton = _get_automaton()
    if automaton is None:
        return []
    return automaton.search(text)


def assess_image(parsed: ParsedDocument) -> SafetyVerdict:
    """读取视觉模型产出，判定图片内容合规性。"""
    safe = parsed.metadata.get("safe", True)
    if safe is False:
        return SafetyVerdict(
            verdict=VERDICT_UNSAFE_IMAGE,
            reason=parsed.metadata.get("unsafe_reason") or "图片内容未通过安全检测",
            category=parsed.metadata.get("category"),
        )
    return SafetyVerdict(verdict=VERDICT_SAFE, reason="", category=parsed.metadata.get("category"))


def assess_text(text: str) -> SafetyVerdict:
    """对文本做敏感词检测。"""
    hits = scan_text(text)
    if hits:
        shown = "、".join(hits[:5])
        return SafetyVerdict(
            verdict=VERDICT_SENSITIVE_TEXT,
            reason=f"文本命中敏感词：{shown}",
            matched_words=hits,
        )
    return SafetyVerdict(verdict=VERDICT_SAFE, reason="")


def assess_content(file_type: str, parsed: ParsedDocument) -> SafetyVerdict:
    """按文件类型分发到对应的安全检测通道。"""
    if not settings.content_safety_enabled:
        return SafetyVerdict(verdict=VERDICT_SAFE, reason="内容安全检测未启用")
    if file_type in IMAGE_TYPES:
        return assess_image(parsed)
    return assess_text(parsed.text)
