"""本地零费用轻压测（不调云端 LLM）。

两种运行位置：
1. 宿主机（默认）：压 HTTP 接口
   python scripts/load_test_local.py --http
   - 压测 A：20 并发 × 60 次打 /health/ready 与测试号登录后的文档列表接口，
     统计成功率与 P50/P95 延迟。
2. app 容器内（scripts 只读挂载）：
   docker compose exec -T app python scripts/load_test_local.py --sandbox
   - 压测 B：6 并发同时触发沙箱简单 Python 计算（1+1），随后 6 并发
     分布式锁 acquire/release；结束后扫描 Redis 锁与租约键，确认全部归零。
"""

from __future__ import annotations

import argparse
import asyncio
import io
import sys
import time

if sys.stdout.encoding and sys.stdout.encoding.lower() not in ("utf-8", "utf8"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

BASE = "http://127.0.0.1:8000"


def _percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, int(round((len(ordered) - 1) * p))))
    return ordered[k]


def _report(title: str, latencies: list[float], errors: list[str], total: int) -> None:
    ok = total - len(errors)
    rate = ok / total if total else 0.0
    print(f"\n[{title}] 请求数 {total} | 成功 {ok} | 成功率 {rate:.0%}")
    print(
        f"  延迟 P50={_percentile(latencies, 0.5) * 1000:.0f}ms  "
        f"P95={_percentile(latencies, 0.95) * 1000:.0f}ms"
    )
    if errors:
        print(f"  错误样本: {errors[0][:120]}")


# ---------------------------------------------------------------------------
# 压测 A：HTTP 接口（宿主机运行）
# ---------------------------------------------------------------------------


async def run_http(concurrency: int, per_endpoint: int) -> None:
    import http.cookiejar

    import httpx

    jar = http.cookiejar.CookieJar()
    async with httpx.AsyncClient(
        base_url=BASE, timeout=30.0, cookies=jar, follow_redirects=True
    ) as client:
        # 测试号登录（写入 cookie）
        r = await client.post("/auth/test-login")
        print(f"测试号登录: HTTP {r.status_code}")

        async def burst(path: str, label: str) -> tuple[list[float], list[str]]:
            latencies: list[float] = []
            errors: list[str] = []
            sem = asyncio.Semaphore(concurrency)

            async def one(i: int) -> None:
                async with sem:
                    t0 = time.perf_counter()
                    try:
                        resp = await client.get(path)
                        await resp.aread()
                        dt = time.perf_counter() - t0
                        if resp.status_code == 200:
                            latencies.append(dt)
                        else:
                            errors.append(f"HTTP {resp.status_code} @ #{i}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{type(exc).__name__}: {exc}"[:120])

            await asyncio.gather(*(one(i) for i in range(per_endpoint)))
            _report(label, latencies, errors, per_endpoint)
            return latencies, errors

        await burst("/health/ready", f"压测 A1：/health/ready（{concurrency} 并发 × {per_endpoint} 次）")
        await burst("/documents", f"压测 A2：/documents 文档列表（{concurrency} 并发 × {per_endpoint} 次）")


# ---------------------------------------------------------------------------
# 压测 B：沙箱并发 + 分布式锁（app 容器内运行）
# ---------------------------------------------------------------------------


async def run_sandbox(concurrency: int) -> None:
    import httpx

    from app.config import get_settings
    from app.services.distributed_lock_service import RedisDistributedLock

    settings = get_settings()
    base = settings.sandbox_url.rstrip("/")
    headers = {}
    if settings.sandbox_token:
        headers["x-sandbox-token"] = settings.sandbox_token

    import redis.asyncio as aioredis

    redis = await aioredis.from_url(settings.redis_url)

    async def count_lock_keys() -> int:
        keys = 0
        async for _key in redis.scan_iter(match="yanshu:lock:*", count=200):
            keys += 1
        return keys

    before = await count_lock_keys()
    print(f"[压测 B] 前置：Redis 锁/租约键 {before} 个（应为 0 或背景业务残留）")

    # B1：6 并发沙箱简单计算
    async with httpx.AsyncClient(timeout=60.0) as client:
        sem = asyncio.Semaphore(concurrency)
        latencies: list[float] = []
        errors: list[str] = []

        async def calc(i: int) -> None:
            async with sem:
                t0 = time.perf_counter()
                try:
                    resp = await client.post(
                        f"{base}/execute",
                        headers=headers,
                        json={"code": f"print(1 + {i})", "timeout_s": 30},
                    )
                    data = resp.json()
                    ok = (
                        resp.status_code == 200
                        and str(data.get("stdout", "")).strip() == str(1 + i)
                    )
                    dt = time.perf_counter() - t0
                    if ok:
                        latencies.append(dt)
                    else:
                        errors.append(f"计算结果不符 @ #{i}: {str(data)[:120]}")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{type(exc).__name__}: {exc}"[:120])

        t0 = time.perf_counter()
        await asyncio.gather(*(calc(i) for i in range(concurrency)))
        wall = time.perf_counter() - t0
    _report(
        f"压测 B1：沙箱并发计算（{concurrency} 并发）", latencies, errors, concurrency
    )
    print(f"  6 题总墙钟 {wall:.1f}s（若接近单题耗时而非 6 倍，说明并发排队生效、无死锁）")

    # B2：6 并发分布式锁 acquire/release（同键互斥 + 异键并行）
    async def lock_cycle(i: int) -> tuple[bool, float]:
        lock = RedisDistributedLock(f"yanshu:lock:loadtest:{i % 2}", ttl_s=30.0, acquire_timeout_s=10.0)
        t0 = time.perf_counter()
        acquired = await lock.acquire()
        dt = time.perf_counter() - t0
        if acquired:
            await asyncio.sleep(0.2)
            await lock.release()
        return acquired, dt

    lock_results = await asyncio.gather(*(lock_cycle(i) for i in range(concurrency)))
    acquired_n = sum(1 for ok, _ in lock_results if ok)
    print(
        f"[压测 B2] 分布式锁：{acquired_n}/{concurrency} 次 acquire 成功并正常 release"
        "（同键 3 个会互斥等待，属预期）"
    )

    after = await count_lock_keys()
    stuck = await count_lock_keys()
    print(f"[压测 B3] 结束后 Redis 锁/租约键: {after} 个（压测自身键应全部释放归零）")
    if after == 0:
        print("  ✅ 无残留锁，无死锁")
    else:
        keys = []
        async for key in redis.scan_iter(match="yanshu:lock:*", count=200):
            keys.append(key)
        print(f"  ⚠ 残留键: {keys[:5]}")
    await redis.aclose()
    _ = stuck


def main() -> None:
    parser = argparse.ArgumentParser(description="本地零费用轻压测")
    parser.add_argument("--http", action="store_true", help="宿主机：压 HTTP 接口（压测 A）")
    parser.add_argument(
        "--sandbox", action="store_true", help="app 容器内：压沙箱并发与分布式锁（压测 B）"
    )
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--per-endpoint", type=int, default=60)
    args = parser.parse_args()
    if args.sandbox:
        asyncio.run(run_sandbox(6))
    else:
        asyncio.run(run_http(args.concurrency, args.per_endpoint))


if __name__ == "__main__":
    main()
