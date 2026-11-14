"""Celery 应用配置。"""

import logging

from celery import Celery

from app.config import get_settings

settings = get_settings()

# 配置 Celery 日志
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

# 创建 Celery 实例
# 使用 threads pool 替代 prefork，避免 asyncpg 连接池在多进程间共享导致的问题
# threads pool 中所有线程共享同一个进程，asyncpg 连接池不会被 fork 复制
celery_app = Celery(
    "lab_management",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=[
        "app.tasks.document_tasks",
        "app.tasks.kg_tasks",
        "app.tasks.recommendation_tasks",
        "app.tasks.eval_tasks",
        "app.tasks.pipeline_tasks",
    ],
)

# Celery 配置
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Shanghai",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=600,  # 单个任务最多运行 10 分钟
    worker_prefetch_multiplier=1,
    # 使用 threads pool：线程共享进程，asyncpg 连接池不会被 fork 复制
    worker_pool="threads",
    # 6 并发：文献批处理每篇要过 Wiki 生成 + 图谱抽取两道大模型工序，
    # 2 并发时 10 篇要 1 小时+；MiniMax API 扛得住 6 路并发（实测）。
    worker_concurrency=6,
    beat_schedule={
        "enrich-recommendation-rules-daily": {
            "task": "app.tasks.recommendation_tasks.enrich_recommendation_rules",
            "schedule": 86400.0,  # 每天一次
        },
        "refresh-journal-feeds-daily": {
            "task": "app.tasks.recommendation_tasks.refresh_journal_feeds",
            "schedule": 86400.0,  # 每天一次：核心期刊最新论文入推荐候选池
        },
        "purge-pipeline-history-daily": {
            "task": "app.tasks.pipeline_tasks.purge_pipeline_history",
            "schedule": 86400.0,  # 每天一次：清理超过保留期的流水线观测记录
        },
    },
)


@celery_app.task(bind=True)
def debug_task(self) -> str:
    """调试任务：验证 Celery 是否正常工作。"""
    return f"Request: {self.request!r}"
