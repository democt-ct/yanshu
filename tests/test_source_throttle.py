"""来源级跨请求节流单元测试（不依赖真实网络）。"""

import asyncio
import contextlib
import time

import pytest

from app.services.source_throttle import SourceThrottle, get_source_throttle


class TestSourceThrottle:
    @pytest.mark.asyncio
    async def test_concurrency_cap(self):
        """同时在途的请求数不超过 concurrency。"""
        throttle = SourceThrottle(concurrency=2, min_interval_s=0)
        in_flight = 0
        peak = 0

        async def worker():
            nonlocal in_flight, peak
            async with throttle:
                in_flight += 1
                peak = max(peak, in_flight)
                await asyncio.sleep(0.02)
                in_flight -= 1

        await asyncio.gather(*(worker() for _ in range(6)))
        assert peak <= 2

    @pytest.mark.asyncio
    async def test_min_interval_between_starts(self):
        """同一来源两次请求的开始时间至少相差 min_interval_s。"""
        interval = 0.05
        throttle = SourceThrottle(concurrency=1, min_interval_s=interval)
        starts: list[float] = []

        async def worker():
            async with throttle:
                starts.append(time.monotonic())

        await asyncio.gather(*(worker() for _ in range(3)))
        starts.sort()
        for earlier, later in zip(starts, starts[1:], strict=False):
            assert later - earlier >= interval - 0.005  # 容忍调度抖动

    @pytest.mark.asyncio
    async def test_cancelled_waiter_releases_slot(self):
        """排队期间被取消（如外层 wait_for 超时）不能泄漏槽位。"""
        throttle = SourceThrottle(concurrency=1, min_interval_s=0)
        async with throttle:
            waiter = asyncio.create_task(throttle.__aenter__())
            await asyncio.sleep(0.01)
            waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiter
        # 若槽位泄漏，这里会永久阻塞
        async with asyncio.timeout(0.5):
            async with throttle:
                pass

    @pytest.mark.asyncio
    async def test_cancelled_during_pacing_releases_slot(self):
        """在启动间隔等待中被取消，同样必须归还信号量。"""
        throttle = SourceThrottle(concurrency=1, min_interval_s=0.3)
        async with throttle:
            pass
        pacing = asyncio.create_task(throttle.__aenter__())
        await asyncio.sleep(0.02)
        pacing.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pacing
        async with asyncio.timeout(1.0):
            async with throttle:
                pass


class TestGetSourceThrottle:
    def teardown_method(self):
        import app.services.source_throttle as st

        st._throttles.clear()

    def test_same_source_shares_instance(self):
        """来源名的大小写/下划线变体取到同一个节流器。"""
        assert get_source_throttle("OpenAlex") is get_source_throttle("openalex")
        assert get_source_throttle("semantic_scholar") is get_source_throttle(
            "Semantic Scholar"
        )

    def test_different_sources_isolated(self):
        assert get_source_throttle("openalex") is not get_source_throttle("crossref")

    def test_semantic_scholar_stricter(self):
        """S2 单独收紧：并发 1 + 更长的启动间隔。"""
        from unittest.mock import patch

        from app.config import get_settings

        settings = get_settings()
        with (
            patch.object(settings, "semantic_scholar_throttle_interval_ms", 3000),
            patch.object(settings, "search_throttle_min_interval_ms", 300),
            patch.object(settings, "search_throttle_concurrency", 2),
        ):
            s2 = get_source_throttle("Semantic Scholar")
            assert s2.concurrency == 1
            assert s2.min_interval_s == pytest.approx(3.0)

            other = get_source_throttle("crossref")
            assert other.concurrency == 2
            assert other.min_interval_s == pytest.approx(0.3)


class TestEffectiveSemanticScholarKey:
    def test_short_placeholder_ignored(self):
        """占位符/过短的 key 视为未配置（官方 key 为 32 位）。"""
        from unittest.mock import patch

        from app.config import get_settings
        from app.services.academic_sources import effective_semantic_scholar_key

        settings = get_settings()
        with patch.object(settings, "semantic_scholar_api_key", "test1234"):
            assert effective_semantic_scholar_key() is None
        with patch.object(settings, "semantic_scholar_api_key", ""):
            assert effective_semantic_scholar_key() is None

    def test_valid_key_returned(self):
        from unittest.mock import patch

        from app.config import get_settings
        from app.services.academic_sources import effective_semantic_scholar_key

        real_key = "x" * 32
        settings = get_settings()
        with patch.object(settings, "semantic_scholar_api_key", real_key):
            assert effective_semantic_scholar_key() == real_key
